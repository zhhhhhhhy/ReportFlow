from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from reportflow.auth import Principal
from reportflow.config import Settings
from reportflow.db import Base, GenerationJob, Template, TemplateVersion, Tenant, create_engine_and_session
from reportflow.metrics import IDEMPOTENCY_DUAL_WRITE_REJECTIONS
from reportflow.production_api import create_production_app
from reportflow.idempotency import (
    IDEMPOTENCY_DIGEST_DOMAIN,
    digest_idempotency_key,
    validate_idempotency_key,
)
from reportflow.repositories import (
    GenerationJobRepository,
    IdempotencyConflict,
    IdempotencyMigrationWindowExpired,
)


def test_idempotency_key_validation_preserves_identity_and_rejects_ambiguity():
    assert validate_idempotency_key("legacy key/中文") == "legacy key/中文"
    for invalid in (None, "", " leading", "trailing ", "line\nbreak", "x" * 256):
        with pytest.raises(ValueError, match="Idempotency-Key"):
            validate_idempotency_key(invalid)


def test_idempotency_digest_is_domain_separated_and_deterministic():
    key = "opaque-client-key"
    expected = hashlib.sha256(IDEMPOTENCY_DIGEST_DOMAIN + key.encode("utf-8")).hexdigest()

    assert digest_idempotency_key(key) == expected
    assert len(expected) == 64
    assert key not in expected


def test_generation_repository_defaults_to_digest_only_and_replays_legacy_rows():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            tenant = Tenant(id="tenant-a", name="Tenant A")
            template = Template(id="template-a", tenant_id=tenant.id, name="Template")
            version = TemplateVersion(
                id="version-a",
                template_id=template.id,
                version=1,
                status="ready",
                original_object_key="templates/a.docx",
                original_filename="a.docx",
                original_sha256="0" * 64,
                original_size_bytes=1,
                parsed_document={},
                annotations=[],
                form_schema={},
            )
            session.add(tenant)
            await session.flush()
            session.add(template)
            await session.flush()
            session.add(version)
            await session.commit()

        repository = GenerationJobRepository(session_factory)
        job, created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id="version-a",
            request_id="request-1",
            form_data={"name": "A"},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="private-client-key",
        )
        assert created is True
        assert job.idempotency_key is None
        assert job.idempotency_key_digest == digest_idempotency_key("private-client-key")

        replay, replay_created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id="version-a",
            request_id="request-2",
            form_data={"name": "A"},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="private-client-key",
        )
        assert replay_created is False
        assert replay.id == job.id

        with pytest.raises(IdempotencyConflict):
            await repository.create_or_get(
                tenant_id="tenant-a",
                template_version_id="version-a",
                request_id="request-3",
                form_data={"name": "different"},
                form_schema_snapshot={},
                annotation_snapshot=[],
                idempotency_key="private-client-key",
            )

        async with session_factory() as session:
            legacy = GenerationJob(
                id="legacy-job",
                tenant_id="tenant-a",
                template_version_id="version-a",
                request_id="legacy-request",
                idempotency_key="legacy-raw-key",
                idempotency_key_digest=None,
                form_data={"name": "Legacy"},
                form_schema_snapshot={},
                annotation_snapshot=[],
                status="queued",
            )
            session.add(legacy)
            await session.commit()

        legacy_replay, legacy_created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id="version-a",
            request_id="request-4",
            form_data={"name": "Legacy"},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="legacy-raw-key",
        )
        assert legacy_created is False
        assert legacy_replay.id == "legacy-job"

        dual_repository = GenerationJobRepository(
            session_factory,
            store_raw_idempotency_keys=True,
            raw_idempotency_write_expires_at=(
                datetime.now(timezone.utc) + timedelta(hours=1)
            ),
        )
        dual_job, _ = await dual_repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id="version-a",
            request_id="request-5",
            form_data={"name": "Dual"},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="approved-dual-key",
        )
        assert dual_job.idempotency_key == "approved-dual-key"
        assert dual_job.idempotency_key_digest == digest_idempotency_key("approved-dual-key")

        async with session_factory() as session:
            stored = (
                await session.execute(
                    select(GenerationJob).where(GenerationJob.id == job.id)
                )
            ).scalar_one()
            assert stored.idempotency_key is None
        await engine.dispose()

    asyncio.run(scenario())


def test_dual_write_requires_explicit_approval_and_cannot_leak_into_digest_mode():
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    with pytest.raises(ValueError, match="显式审批"):
        Settings(REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual", _env_file=None)
    with pytest.raises(ValueError, match="审批字段只能用于 dual"):
        Settings(REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True, _env_file=None)
    with pytest.raises(ValueError, match="审批单 ID"):
        Settings(
            REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual",
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="带时区截止时间"):
        Settings(
            REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual",
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True,
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID="CHG-20260811-001",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="最长为 24 小时"):
        Settings(
            REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual",
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True,
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID="CHG-20260811-001",
            REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT=(
                datetime.now(timezone.utc) + timedelta(hours=25)
            ),
            _env_file=None,
        )

    settings = Settings(
        REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual",
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True,
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID="CHG-20260811-001",
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT=future,
        _env_file=None,
    )
    assert settings.idempotency_key_storage_mode == "dual"
    assert settings.idempotency_dual_write_expires_at == future


def test_expired_dual_write_rejects_new_raw_key_but_allows_legacy_replay():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            tenant = Tenant(id="tenant-a", name="Tenant A")
            template = Template(id="template-a", tenant_id=tenant.id, name="Template")
            version = TemplateVersion(
                id="version-a",
                template_id=template.id,
                version=1,
                status="ready",
                original_object_key="templates/a.docx",
                original_filename="a.docx",
                original_sha256="0" * 64,
                original_size_bytes=1,
                parsed_document={},
                annotations=[],
                form_schema={},
            )
            session.add(tenant)
            await session.flush()
            session.add(template)
            await session.flush()
            session.add(version)
            await session.flush()
            session.add(
                GenerationJob(
                    id="legacy-job",
                    tenant_id="tenant-a",
                    template_version_id="version-a",
                    request_id="legacy-request",
                    idempotency_key="legacy-key",
                    idempotency_key_digest=None,
                    form_data={},
                    form_schema_snapshot={},
                    annotation_snapshot=[],
                    status="queued",
                )
            )
            await session.commit()

        repository = GenerationJobRepository(
            session_factory,
            store_raw_idempotency_keys=True,
            raw_idempotency_write_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ),
        )
        replay, created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id="version-a",
            request_id="replay-request",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="legacy-key",
        )
        assert created is False
        assert replay.id == "legacy-job"

        with pytest.raises(IdempotencyMigrationWindowExpired):
            await repository.create_or_get(
                tenant_id="tenant-a",
                template_version_id="version-a",
                request_id="new-request",
                form_data={},
                form_schema_snapshot={},
                annotation_snapshot=[],
                idempotency_key="new-key",
            )
        async with session_factory() as session:
            jobs = list((await session.execute(select(GenerationJob))).scalars())
            assert [job.id for job in jobs] == ["legacy-job"]
        await engine.dispose()

    asyncio.run(scenario())


def test_api_returns_stable_503_when_dual_write_window_expires():
    async def scenario() -> None:
        class FakeAuthenticator:
            def authenticate(self, authorization, demo_tenant):
                return Principal(subject="subject", tenant_id="tenant-a")

        class FakeIdentities:
            async def ensure_principal(self, principal):
                return "user-a"

            async def effective_roles(self, tenant_id, user_id):
                return ("member",)

        class FakeTemplates:
            async def get_version(self, tenant_id, version_id):
                return SimpleNamespace(
                    id=version_id,
                    parsed_document={"file_name": "template.docx", "blocks": []},
                    annotations=[],
                    form_schema={"template_name": "Template", "fields": []},
                    original_filename="template.docx",
                    created_at=datetime.now(timezone.utc),
                    original_sha256="0" * 64,
                    original_size_bytes=1,
                )

        class ExpiredJobs:
            async def create_or_get(self, **kwargs):
                raise IdempotencyMigrationWindowExpired()

        class FakeAudits:
            def __init__(self):
                self.events = []

            async def append(self, **kwargs):
                self.events.append(kwargs)

        settings = Settings(
            REPORTFLOW_RATE_LIMIT_ENABLED=False,
            _env_file=None,
        )
        app = create_production_app(settings)
        audits = FakeAudits()
        app.state.authenticator = FakeAuthenticator()
        app.state.runtime = SimpleNamespace(
            settings=settings,
            identities=FakeIdentities(),
            templates=FakeTemplates(),
            jobs=ExpiredJobs(),
            audits=audits,
        )
        before = IDEMPOTENCY_DUAL_WRITE_REJECTIONS._value.get()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/generation-jobs",
                headers={
                    "X-ReportFlow-Demo-Tenant": "tenant-a",
                    "Idempotency-Key": "new-key",
                },
                json={
                    "template_version_id": "version-a",
                    "form_data": {},
                },
            )

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "60"
        assert response.json() == {
            "code": "IDEMPOTENCY_MIGRATION_WINDOW_EXPIRED",
            "message": "服务迁移窗口已结束，请稍后重试",
        }
        assert IDEMPOTENCY_DUAL_WRITE_REJECTIONS._value.get() == before + 1
        assert audits.events[0]["outcome"] == "migration_window_expired"
        assert audits.events[0]["metadata"] == {
            "reason": "idempotency_dual_write_expired"
        }

    asyncio.run(scenario())
