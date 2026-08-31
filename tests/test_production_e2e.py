from __future__ import annotations

import asyncio
import hashlib
import io
from types import SimpleNamespace

import httpx
from docx import Document
from sqlalchemy import select

from reportflow.config import Settings
from reportflow.db import Artifact, AuditEvent, Base
from reportflow.generation_worker import GenerationProcessor
from reportflow.jobs import JobMessage
from reportflow.production_api import create_production_app
from reportflow.runtime import ProductionRuntime


class FakeRedis:
    async def ping(self):
        return True


class FakeQueue:
    def __init__(self):
        self.redis = FakeRedis()
        self.published: list[str] = []

    async def enqueue(self, job_id: str, kind=None) -> str:
        self.published.append(job_id)
        return f"fake-{len(self.published)}"

    async def close(self) -> None:
        return None


def make_template() -> bytes:
    document = Document()
    document.add_paragraph("公司名称：旧公司")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def test_production_api_and_worker_complete_a_real_local_flow(tmp_path):
    async def scenario() -> None:
        settings = Settings(
            REPORTFLOW_ENVIRONMENT="development",
            REPORTFLOW_DEV_AUTH_ENABLED=True,
            REPORTFLOW_IDENTITY_AUTO_PROVISION=True,
            REPORTFLOW_MAX_ACTIVE_GENERATION_JOBS_PER_TENANT=1,
            REPORTFLOW_GENERATION_CAPACITY_RETRY_AFTER_SECONDS=17,
            REPORTFLOW_DATABASE_URL="sqlite+aiosqlite:///:memory:",
            REPORTFLOW_DATA_DIR=tmp_path,
            REPORTFLOW_ARTIFACT_DOWNLOAD_TEMP_DIR=tmp_path / "downloads",
            REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS=1,
            REPORTFLOW_ARTIFACT_DOWNLOAD_ACQUIRE_TIMEOUT_SECONDS=0.1,
            REPORTFLOW_ARTIFACT_DOWNLOAD_RETRY_AFTER_SECONDS=7,
            REPORTFLOW_ARTIFACT_RETENTION_DAYS=1,
            REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=True,
            _env_file=None,
        )
        runtime = ProductionRuntime.create(settings)
        async with runtime.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        runtime.queue = FakeQueue()

        original_create = ProductionRuntime.create
        ProductionRuntime.create = classmethod(lambda cls, settings=None: runtime)
        try:
            app = create_production_app(settings)
            headers = {"X-ReportFlow-Demo-Tenant": "e2e-tenant"}
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    ready = await client.get("/health/ready")
                    assert ready.status_code == 200, ready.text
                    upload = await client.post(
                        "/api/v1/templates",
                        headers=headers,
                        files={"file": ("e2e.docx", make_template(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                    )
                    assert upload.status_code == 201, upload.text
                    version_id = upload.json()["template_version_id"]
                    listed = await client.get("/api/v1/templates", headers=headers)
                    assert listed.status_code == 200, listed.text
                    assert version_id in {
                        item["template_version_id"]
                        for item in listed.json()["templates"]
                    }
                    other_tenant = {"X-ReportFlow-Demo-Tenant": "other-tenant"}
                    hidden = await client.get(
                        f"/api/v1/templates/{version_id}", headers=other_tenant
                    )
                    assert hidden.status_code == 404
                    unauthenticated = await client.get(f"/api/v1/templates/{version_id}")
                    assert unauthenticated.status_code == 401

                    suggestions = await client.get(
                        f"/api/v1/templates/{version_id}/suggestions", headers=headers
                    )
                    assert suggestions.status_code == 200, suggestions.text
                    suggestion_payload = suggestions.json()
                    assert suggestion_payload["agent_run"]["template_version_id"] == version_id
                    assert suggestion_payload["agent_run"]["document_snapshot_sha256"]
                    assert suggestion_payload["agent_run"]["final_suggestion_count"] == len(
                        suggestion_payload["suggestions"]
                    )
                    suggestion = suggestion_payload["suggestions"][0]
                    target = suggestion["targets"][0]

                    annotations = await client.put(
                        f"/api/v1/templates/{version_id}/annotations",
                        headers={**headers, "Content-Type": "application/json"},
                        json={
                            "annotations": [{
                                "block_id": target["block_id"],
                                "block_uid": target["block_uid"],
                                "field_key": suggestion["field_key"],
                                "field_label": suggestion["field_label"],
                                "field_type": suggestion["field_type"],
                                "replace_mode": suggestion["replace_mode"],
                            }]
                        },
                    )
                    assert annotations.status_code == 200, annotations.text

                    opaque_field_key = "user-supplied-opaque-key"
                    invalid_form = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "invalid-opaque-field",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {
                                suggestion["field_key"]: "新公司",
                                opaque_field_key: "private-value",
                            },
                        },
                    )
                    assert invalid_form.status_code == 422
                    assert invalid_form.json() == {
                        "code": "FORM_VALIDATION_FAILED",
                        "message": "表单数据校验失败",
                        "issues": [
                            {
                                "field_key": "*",
                                "code": "unknown_field",
                                "message": "包含当前 Schema 未定义的字段",
                            }
                        ],
                    }
                    assert opaque_field_key not in invalid_form.text
                    assert "private-value" not in invalid_form.text

                    pdf_disabled = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "pdf-disabled",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "新公司"},
                            "convert_pdf": True,
                        },
                    )
                    assert pdf_disabled.status_code == 422
                    assert pdf_disabled.json() == {
                        "code": "VALIDATION_FAILED",
                        "message": "请求参数校验失败",
                    }

                    created = await client.post(
                        "/api/v1/generation-jobs",
                        headers={**headers, "Idempotency-Key": "e2e-key", "Content-Type": "application/json"},
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "新公司"},
                        },
                    )
                    assert created.status_code == 202, created.text
                    job_id = created.json()["job_id"]
                    replay = await client.post(
                        "/api/v1/generation-jobs",
                        headers={**headers, "Idempotency-Key": "e2e-key", "Content-Type": "application/json"},
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "新公司"},
                        },
                    )
                    assert replay.status_code == 200
                    assert replay.json()["job_id"] == job_id

                    await GenerationProcessor(runtime).handle(
                        JobMessage(message_id="fake-1", job_id=job_id)
                    )
                    job = await client.get(f"/api/v1/generation-jobs/{job_id}", headers=headers)
                    assert job.status_code == 200, job.text
                    assert job.json()["status"] == "succeeded"
                    assert job.json()["canceled_at"] is None
                    terminal_cancel = await client.post(
                        f"/api/v1/generation-jobs/{job_id}/cancel",
                        headers=headers,
                    )
                    assert terminal_cancel.status_code == 409
                    artifact_id = job.json()["artifact_id"]
                    async with runtime.session_factory() as session:
                        artifact_record = await session.get(Artifact, artifact_id)
                        assert artifact_record is not None
                        artifact_record.filename = "中文报告.docx"
                        await session.commit()
                    assert artifact_record.expires_at is not None
                    assert artifact_record.deleted_at is None

                    await app.state.artifact_download_semaphore.acquire()
                    try:
                        saturated_download = await client.get(
                            f"/api/v1/artifacts/{artifact_id}/download",
                            headers=headers,
                        )
                    finally:
                        app.state.artifact_download_semaphore.release()
                    assert saturated_download.status_code == 503
                    assert saturated_download.headers["Retry-After"] == "7"
                    assert saturated_download.json() == {
                        "code": "ARTIFACT_DOWNLOAD_CAPACITY_EXCEEDED",
                        "message": "下载服务当前繁忙，请稍后重试",
                    }

                    cross_tenant_artifact = await client.get(
                        f"/api/v1/artifacts/{artifact_id}/download", headers=other_tenant
                    )
                    assert cross_tenant_artifact.status_code == 404
                    artifact = await client.get(
                        f"/api/v1/artifacts/{artifact_id}/download", headers=headers
                    )
                    assert artifact.status_code == 200, artifact.text
                    filled_document = Document(io.BytesIO(artifact.content))
                    assert "新公司" in "\n".join(
                        paragraph.text for paragraph in filled_document.paragraphs
                    )
                    assert artifact.headers["X-Artifact-SHA256"] == hashlib.sha256(artifact.content).hexdigest()
                    assert artifact.headers["Cache-Control"] == "no-store"
                    assert artifact.headers["X-Content-Type-Options"] == "nosniff"
                    assert artifact.headers["Referrer-Policy"] == "no-referrer"
                    assert artifact.headers["Content-Length"] == str(len(artifact.content))
                    assert artifact.headers["Content-Disposition"] == (
                        'attachment; filename="artifact.docx"; '
                        "filename*=UTF-8''%E4%B8%AD%E6%96%87%E6%8A%A5%E5%91%8A.docx"
                    )
                    assert list((tmp_path / "downloads").iterdir()) == []

                    runtime.object_store.put(
                        artifact_record.object_key,
                        b"tampered-artifact",
                        artifact_record.content_type,
                    )
                    corrupted_download = await client.get(
                        f"/api/v1/artifacts/{artifact_id}/download",
                        headers=headers,
                    )
                    assert corrupted_download.status_code == 500
                    assert list((tmp_path / "downloads").iterdir()) == []
                    await asyncio.wait_for(
                        app.state.artifact_download_semaphore.acquire(),
                        timeout=0.5,
                    )
                    app.state.artifact_download_semaphore.release()

                    capacity_holder = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "capacity-holder",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "占用配额"},
                        },
                    )
                    assert capacity_holder.status_code == 202
                    capacity_holder_id = capacity_holder.json()["job_id"]
                    capacity_replay = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "capacity-holder",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "占用配额"},
                        },
                    )
                    assert capacity_replay.status_code == 200
                    assert capacity_replay.json()["job_id"] == capacity_holder_id
                    capacity_rejected = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "capacity-overflow",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "超过配额"},
                        },
                    )
                    assert capacity_rejected.status_code == 429
                    assert capacity_rejected.headers["Retry-After"] == "17"
                    assert capacity_rejected.json() == {
                        "code": "GENERATION_CAPACITY_EXCEEDED",
                        "message": "租户活动生成任务已达上限，请稍后重试",
                    }
                    cross_tenant_cancel = await client.post(
                        f"/api/v1/generation-jobs/{capacity_holder_id}/cancel",
                        headers=other_tenant,
                    )
                    assert cross_tenant_cancel.status_code == 404
                    canceled = await client.post(
                        f"/api/v1/generation-jobs/{capacity_holder_id}/cancel",
                        headers=headers,
                    )
                    assert canceled.status_code == 200, canceled.text
                    assert canceled.json()["status"] == "canceled"
                    assert canceled.json()["error_code"] == "GENERATION_CANCELED"
                    assert canceled.json()["canceled_at"] is not None
                    canceled_at = canceled.json()["canceled_at"]
                    repeated_cancel = await client.post(
                        f"/api/v1/generation-jobs/{capacity_holder_id}/cancel",
                        headers=headers,
                    )
                    assert repeated_cancel.status_code == 200
                    assert repeated_cancel.json()["canceled_at"] == canceled_at
                    handled_canceled = await GenerationProcessor(runtime).handle(
                        JobMessage(
                            message_id="capacity-holder-message",
                            job_id=capacity_holder_id,
                        )
                    )
                    assert handled_canceled is True
                    canceled_status = await client.get(
                        f"/api/v1/generation-jobs/{capacity_holder_id}",
                        headers=headers,
                    )
                    assert canceled_status.json()["status"] == "canceled"

                    queued_before_archive = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "archive-survival-job",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "归档前已入队"},
                        },
                    )
                    assert queued_before_archive.status_code == 202
                    queued_before_archive_id = queued_before_archive.json()["job_id"]

                    archived = await client.post(
                        f"/api/v1/templates/{version_id}/archive",
                        headers=headers,
                    )
                    assert archived.status_code == 200, archived.text
                    assert archived.json()["status"] == "archived"
                    await GenerationProcessor(runtime).handle(
                        JobMessage(
                            message_id="archive-survival",
                            job_id=queued_before_archive_id,
                        )
                    )
                    survived = await client.get(
                        f"/api/v1/generation-jobs/{queued_before_archive_id}",
                        headers=headers,
                    )
                    assert survived.status_code == 200
                    assert survived.json()["status"] == "succeeded"
                    archived_detail = await client.get(
                        f"/api/v1/templates/{version_id}",
                        headers=headers,
                    )
                    assert archived_detail.status_code == 200
                    assert archived_detail.json()["status"] == "archived"
                    active_listing = await client.get(
                        "/api/v1/templates",
                        headers=headers,
                    )
                    assert version_id not in {
                        item["template_version_id"]
                        for item in active_listing.json()["templates"]
                    }
                    archived_listing = await client.get(
                        "/api/v1/templates?include_archived=true",
                        headers=headers,
                    )
                    assert version_id in {
                        item["template_version_id"]
                        for item in archived_listing.json()["templates"]
                    }
                    blocked = await client.get(
                        f"/api/v1/templates/{version_id}/suggestions",
                        headers=headers,
                    )
                    assert blocked.status_code == 404
                    blocked_job = await client.post(
                        "/api/v1/generation-jobs",
                        headers={
                            **headers,
                            "Idempotency-Key": "archived-job",
                            "Content-Type": "application/json",
                        },
                        json={
                            "template_version_id": version_id,
                            "form_data": {suggestion["field_key"]: "再次生成"},
                        },
                    )
                    assert blocked_job.status_code == 404
                    blocked_annotations = await client.put(
                        f"/api/v1/templates/{version_id}/annotations",
                        headers=headers,
                        json={"annotations": []},
                    )
                    assert blocked_annotations.status_code == 404
                    repeat_archive = await client.post(
                        f"/api/v1/templates/{version_id}/archive",
                        headers=headers,
                    )
                    assert repeat_archive.status_code == 200
                    assert repeat_archive.json()["status"] == "archived"

                    async with runtime.session_factory() as session:
                        result = await session.execute(select(AuditEvent))
                        events = list(result.scalars().all())
                    actor_actions = {
                        event.action for event in events if event.actor_id is not None
                    }
                    assert {
                        "template.upload",
                        "template.annotations.updated",
                        "generation.requested",
                        "generation.rejected",
                        "generation.canceled",
                        "artifact.downloaded",
                        "template.archived",
                    } <= actor_actions
        finally:
            ProductionRuntime.create = original_create
            await runtime.close()

    asyncio.run(scenario())
