from __future__ import annotations

import base64
import io
import asyncio
import hashlib
from types import SimpleNamespace

import httpx
from datetime import datetime, timedelta, timezone

import pytest
from docx import Document
from sqlalchemy import select

from reportflow.db import Base, GenerationJobImageAsset, ImageAsset, create_engine_and_session
from reportflow.errors import TemplateValidationError
from reportflow.image_assets import (
    ImageReplacement,
    inspect_image,
    resolve_image_replacements,
    store_image_asset,
)
from reportflow.config import Settings
from reportflow.models import FieldAnnotation, FieldType, FormSchema
from reportflow.parser import parse_docx
from reportflow.suggestions import build_suggestions
from reportflow.generation_worker import GenerationProcessor
from reportflow.jobs import JobMessage
from reportflow.production_api import create_production_app
from reportflow.production_service import ProductionTemplateService
from reportflow.runtime import ProductionRuntime
from reportflow.repositories import (
    GenerationJobRepository,
    IdentityRepository,
    ImageAssetNotFound,
    ImageAssetRepository,
    TemplateRepository,
)
from reportflow.auth import Principal
from reportflow.renderer import fill_docx
from reportflow.validation import image_asset_ids, validate_annotations, validate_form_data

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def make_image_template() -> bytes:
    document = Document()
    document.add_paragraph("报告封面")
    run = document.add_paragraph().add_run()
    run.add_picture(io.BytesIO(PNG))
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def test_image_suggestion_uses_a_distinct_image_field_key():
    document = Document()
    document.add_paragraph("公司名称：旧公司")
    document.add_paragraph().add_run().add_picture(io.BytesIO(PNG))
    output = io.BytesIO()
    document.save(output)
    parsed = parse_docx(output.getvalue(), "image.docx")
    suggestions = build_suggestions(parsed.blocks)
    image_suggestions = [item for item in suggestions if item.field_type == FieldType.image]
    assert len(image_suggestions) == 1
    assert image_suggestions[0].field_key == "image_company_name"
    assert image_suggestions[0].field_label == "公司名称"


def test_image_field_is_validated_and_replaced_in_docx():
    parsed = parse_docx(make_image_template(), "image.docx")
    block = next(item for item in parsed.blocks if item.block_type.value == "image")
    annotation = FieldAnnotation(
        block_id=block.block_id,
        block_uid=block.block_uid,
        field_key="logo",
        field_label="标志",
        field_type=FieldType.image,
    )
    normalized = validate_annotations(parsed.blocks, [annotation])
    schema = FormSchema.model_validate({
        "fields": [{
            "field_key": "logo",
            "field_label": "标志",
            "field_type": "image",
        }]
    })
    form_data = validate_form_data(schema, {"logo": {"asset_id": "asset-1"}})
    assert image_asset_ids(schema, form_data) == ["asset-1"]

    filled, summary = fill_docx(
        make_image_template(),
        parsed.blocks,
        normalized,
        form_data,
        image_replacements={
            "logo": ImageReplacement(
                content=PNG,
                content_type="image/png",
                sha256=__import__("hashlib").sha256(PNG).hexdigest(),
            )
        },
    )
    output = Document(io.BytesIO(filled))
    image_part = next(
        part for part in output.part.related_parts.values()
        if getattr(part, "content_type", "") == "image/png"
    )
    assert image_part.blob == PNG
    assert summary.filled_count == 1
    assert summary.skipped_count == 0


def test_generation_image_total_budget_rejects_before_second_object_read():
    class Assets:
        async def get_active(self, tenant_id, asset_id):
            return SimpleNamespace(
                id=asset_id,
                size_bytes=len(PNG),
                object_key=f"images/{asset_id}",
                sha256=hashlib.sha256(PNG).hexdigest(),
                content_type="image/png",
            )

    class Store:
        def __init__(self):
            self.reads = 0

        def get(self, key, max_bytes):
            self.reads += 1
            return PNG

    store = Store()
    runtime = SimpleNamespace(
        settings=SimpleNamespace(
            max_image_asset_bytes=1024,
            max_generation_image_bytes_per_job=len(PNG) + 1,
        ),
        image_assets=Assets(),
        object_store=store,
    )
    blocks = [SimpleNamespace(block_id="image-1"), SimpleNamespace(block_id="image-2")]
    annotations = [
        FieldAnnotation(
            block_id="image-1",
            field_key="first",
            field_label="第一张",
            field_type=FieldType.image,
        ),
        FieldAnnotation(
            block_id="image-2",
            field_key="second",
            field_label="第二张",
            field_type=FieldType.image,
        ),
    ]

    async def scenario() -> None:
        with pytest.raises(TemplateValidationError, match="总大小"):
            await resolve_image_replacements(
                runtime,
                "tenant-a",
                blocks,
                annotations,
                {"first": {"asset_id": "a"}, "second": {"asset_id": "b"}},
            )

    asyncio.run(scenario())
    assert store.reads == 1


def test_image_annotations_fail_closed_for_non_image_blocks_and_bad_refs():
    parsed = parse_docx(make_image_template(), "image.docx")
    paragraph = next(item for item in parsed.blocks if item.block_type.value == "paragraph")
    with pytest.raises(TemplateValidationError):
        validate_annotations(parsed.blocks, [FieldAnnotation(
            block_id=paragraph.block_id,
            block_uid=paragraph.block_uid,
            field_key="logo",
            field_label="标志",
            field_type=FieldType.image,
        )])
    schema = FormSchema.model_validate({
        "fields": [{"field_key": "logo", "field_label": "标志", "field_type": "image"}]
    })
    with pytest.raises(Exception) as error:
        validate_form_data(schema, {"logo": "asset-1"})
    assert "invalid_image_asset_ref" in str(error.value.issues)
    with pytest.raises(TemplateValidationError):
        inspect_image(b"not-an-image", 1024)


def test_generation_job_image_refs_are_tenant_scoped_and_released_on_terminal_state():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="image-user", tenant_id="tenant-image", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="tenant-image",
            name="image",
            original_filename="image.docx",
            original_object_key="templates/image.docx",
            original_sha256="a" * 64,
            original_size_bytes=1,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        assets = ImageAssetRepository(session_factory)
        asset = await assets.create(
            tenant_id="tenant-image",
            object_key="tenants/tenant-image/image-assets/a.bin",
            content_type="image/png",
            sha256="b" * 64,
            size_bytes=len(PNG),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        repository = GenerationJobRepository(session_factory)
        with pytest.raises(ImageAssetNotFound):
            await repository.create_or_get(
                tenant_id="tenant-image",
                template_version_id=version.id,
                request_id="missing-image-request",
                form_data={"logo": {"asset_id": "missing-image"}},
                form_schema_snapshot={"fields": []},
                annotation_snapshot=[],
                idempotency_key="missing-image-job",
                image_asset_ids=["missing-image"],
            )
        job, created = await repository.create_or_get(
            tenant_id="tenant-image",
            template_version_id=version.id,
            request_id="image-request",
            form_data={"logo": {"asset_id": asset.id}},
            form_schema_snapshot={"fields": []},
            annotation_snapshot=[],
            idempotency_key="image-job",
            image_asset_ids=[asset.id],
        )
        assert created is True
        async with session_factory() as session:
            refs = list((await session.execute(select(GenerationJobImageAsset))).scalars())
        assert len(refs) == 1
        with pytest.raises(ImageAssetNotFound):
            await assets.get_active("other-tenant", asset.id)

        job, claimed = await repository.claim_running(
            job.id, "image-first-attempt", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            job.id, "TEMP", "retry", retryable=True, lease_token="image-first-attempt"
        )
        async with session_factory() as session:
            assert (await session.execute(select(GenerationJobImageAsset))).scalar_one_or_none() is not None
        job, claimed = await repository.claim_running(
            job.id, "image-second-attempt", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            job.id, "FINAL", "done", retryable=False, lease_token="image-second-attempt"
        )
        async with session_factory() as session:
            assert (await session.execute(select(GenerationJobImageAsset))).scalar_one_or_none() is None
        await engine.dispose()

    asyncio.run(scenario())


def test_worker_completes_image_asset_generation_end_to_end(tmp_path):
    async def scenario() -> None:
        settings = Settings(
            REPORTFLOW_ENVIRONMENT="development",
            REPORTFLOW_DATABASE_URL="sqlite+aiosqlite:///:memory:",
            REPORTFLOW_DATA_DIR=tmp_path,
            REPORTFLOW_RATE_LIMIT_ENABLED=False,
            _env_file=None,
        )
        runtime = ProductionRuntime.create(settings)
        async with runtime.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory=runtime.session_factory).ensure_principal(
            Principal(
                subject="worker-image-user", tenant_id="worker-image-tenant", roles=("member",)
            )
        )
        service = ProductionTemplateService(runtime)
        version = await service.upload(
            tenant_id="worker-image-tenant",
            content=make_image_template(),
            filename="image.docx",
            request_id="worker-image-upload",
        )
        parsed = parse_docx(make_image_template(), "image.docx")
        block = next(item for item in parsed.blocks if item.block_type.value == "image")
        annotation = FieldAnnotation(
            block_id=block.block_id,
            block_uid=block.block_uid,
            field_key="logo",
            field_label="标志",
            field_type=FieldType.image,
        )
        version = await service.save_annotations(
            "worker-image-tenant", version.id, [annotation]
        )
        asset = await store_image_asset(runtime, "worker-image-tenant", PNG, content_type_hint="image/png")
        record = service.as_record(version)
        form_data = validate_form_data(
            record.form_schema,
            {"logo": {"asset_id": asset.id}},
            max_fields=settings.max_form_fields,
            max_value_bytes=settings.max_form_value_bytes,
        )
        job, _ = await GenerationJobRepository(runtime.session_factory).create_or_get(
            tenant_id="worker-image-tenant",
            template_version_id=version.id,
            request_id="worker-image-job",
            form_data=form_data,
            form_schema_snapshot=record.form_schema,
            annotation_snapshot=record.annotations,
            idempotency_key="worker-image-key",
            image_asset_ids=image_asset_ids(record.form_schema, form_data),
        )
        assert await GenerationProcessor(runtime).handle(
            JobMessage(message_id="worker-image-message", job_id=job.id)
        ) is True
        completed = await runtime.jobs.get("worker-image-tenant", job.id)
        assert completed.status == "succeeded"
        artifact = await runtime.jobs.get_artifact("worker-image-tenant", completed.artifact_id)
        assert f"/jobs/{job.id}/attempts/" in artifact.object_key
        content = runtime.object_store.get(artifact.object_key)
        output = Document(io.BytesIO(content))
        assert any(
            getattr(part, "content_type", "") == "image/png" and part.blob == PNG
            for part in output.part.related_parts.values()
        )
        await runtime.close()

    asyncio.run(scenario())


class _FakeRedis:
    async def ping(self):
        return True


class _FakeQueue:
    def __init__(self):
        self.redis = _FakeRedis()

    async def close(self):
        return None


def test_image_asset_upload_api_is_tenant_scoped_and_audited(tmp_path):
    async def scenario() -> None:
        settings = Settings(
            REPORTFLOW_ENVIRONMENT="development",
            REPORTFLOW_DEV_AUTH_ENABLED=True,
            REPORTFLOW_IDENTITY_AUTO_PROVISION=True,
            REPORTFLOW_RATE_LIMIT_ENABLED=False,
            REPORTFLOW_DATABASE_URL="sqlite+aiosqlite:///:memory:",
            REPORTFLOW_DATA_DIR=tmp_path,
            _env_file=None,
        )
        runtime = ProductionRuntime.create(settings)
        async with runtime.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        runtime.queue = _FakeQueue()
        original_create = ProductionRuntime.create
        ProductionRuntime.create = classmethod(lambda cls, settings=None: runtime)
        try:
            app = create_production_app(settings)
            headers = {"X-ReportFlow-Demo-Tenant": "image-api-tenant"}
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/api/v1/image-assets",
                        headers=headers,
                        files={"file": ("logo.png", PNG, "image/png")},
                    )
                    assert response.status_code == 201, response.text
                    payload = response.json()
                    assert payload["content_type"] == "image/png"
                    assert payload["size_bytes"] == len(PNG)
                    async with runtime.session_factory() as session:
                        asset = await session.get(ImageAsset, payload["asset_id"])
                    assert asset is not None
                    assert asset.tenant_id == "image-api-tenant"
                    assert runtime.object_store.exists(asset.object_key)
                    assert response.headers["Cache-Control"] == "no-store"
        finally:
            ProductionRuntime.create = original_create
            await runtime.close()

    asyncio.run(scenario())
