from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from reportflow.artifact_cleanup import ArtifactCleanupService
from reportflow.auth import Principal
from reportflow.db import (
    Artifact,
    AuditEvent,
    Base,
    GenerationJob,
    ImageAsset,
    JobOutbox,
    Template,
    TemplateVersion,
    create_engine_and_session,
)
from reportflow.storage import LocalObjectStore
from reportflow.repositories import (
    AuditContext,
    GenerationJobRepository,
    IdentityRepository,
    ImageAssetRepository,
    TemplateRepository,
)


async def _database(tenant_id: str, subject: str):
    engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    actor_id = await IdentityRepository(session_factory).ensure_principal(
        Principal(subject=subject, tenant_id=tenant_id, roles=("editor",))
    )
    return engine, session_factory, actor_id


async def _template(repository: TemplateRepository, tenant_id: str):
    return await repository.create_version(
        tenant_id=tenant_id,
        name="atomic",
        original_filename="atomic.docx",
        original_object_key=f"tenants/{tenant_id}/templates/atomic.docx",
        original_sha256="a" * 64,
        original_size_bytes=10,
        parsed_document={},
        annotations=[],
        form_schema={},
    )


def test_template_and_image_audits_commit_with_business_mutations():
    async def scenario() -> None:
        tenant_id = "atomic-content"
        engine, session_factory, actor_id = await _database(tenant_id, "atomic-editor")
        templates = TemplateRepository(session_factory)
        version = await templates.create_version(
            tenant_id=tenant_id,
            name="atomic",
            original_filename="atomic.docx",
            original_object_key="tenants/atomic-content/templates/atomic.docx",
            original_sha256="a" * 64,
            original_size_bytes=10,
            parsed_document={},
            annotations=[],
            form_schema={},
            audit=AuditContext(
                request_id="template-create",
                actor_id=actor_id,
                action="template.upload",
                resource_type="template_version",
                outcome="success",
            ),
        )
        await templates.save_version_annotations(
            tenant_id=tenant_id,
            version_id=version.id,
            annotations=[{"field_id": "field-1"}],
            form_schema={"template_name": "atomic"},
            audit=AuditContext(
                request_id="template-annotations",
                actor_id=actor_id,
                action="template.annotations.updated",
                resource_type="template_version",
                outcome="success",
            ),
        )
        await templates.archive_version(
            tenant_id,
            version.id,
            audit=AuditContext(
                request_id="template-archive",
                actor_id=actor_id,
                action="template.archived",
                resource_type="template_version",
                outcome="success",
            ),
        )
        images = ImageAssetRepository(session_factory)
        asset = await images.create(
            tenant_id=tenant_id,
            object_key="tenants/atomic-content/image-assets/a.bin",
            content_type="image/png",
            sha256="b" * 64,
            size_bytes=8,
            audit=AuditContext(
                request_id="image-create",
                actor_id=actor_id,
                action="image_asset.uploaded",
                resource_type="image_asset",
                outcome="success",
            ),
        )

        async with session_factory() as session:
            events = list(
                (
                    await session.execute(
                        select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
                    )
                ).scalars()
            )
        assert {event.action for event in events} == {
            "template.upload",
            "template.annotations.updated",
            "template.archived",
            "image_asset.uploaded",
        }
        assert {event.actor_id for event in events} == {actor_id}
        archived = next(event for event in events if event.action == "template.archived")
        assert archived.metadata_json == {"changed": True}
        uploaded = next(event for event in events if event.resource_id == asset.id)
        assert uploaded.action == "image_asset.uploaded"
        await engine.dispose()

    asyncio.run(scenario())


def test_audit_constraint_failure_rolls_back_template_and_image_creation():
    async def scenario() -> None:
        tenant_id = "atomic-content-rollback"
        engine, session_factory, _actor_id = await _database(
            tenant_id, "atomic-rollback-editor"
        )
        bad_audit = AuditContext(
            request_id="bad-actor",
            actor_id="missing-user",
            action="template.upload",
            resource_type="template_version",
            outcome="success",
        )
        with pytest.raises(IntegrityError):
            await TemplateRepository(session_factory).create_version(
                tenant_id=tenant_id,
                name="must-rollback",
                original_filename="rollback.docx",
                original_object_key="templates/rollback.docx",
                original_sha256="c" * 64,
                original_size_bytes=10,
                parsed_document={},
                annotations=[],
                form_schema={},
                audit=bad_audit,
            )
        with pytest.raises(IntegrityError):
            await ImageAssetRepository(session_factory).create(
                tenant_id=tenant_id,
                object_key="images/rollback.png",
                content_type="image/png",
                sha256="d" * 64,
                size_bytes=8,
                audit=AuditContext(
                    request_id="bad-image-actor",
                    actor_id="missing-user",
                    action="image_asset.uploaded",
                    resource_type="image_asset",
                    outcome="success",
                ),
            )

        async with session_factory() as session:
            assert await session.scalar(select(func.count(Template.id))) == 0
            assert await session.scalar(select(func.count(TemplateVersion.id))) == 0
            assert await session.scalar(select(func.count(ImageAsset.id))) == 0
            assert await session.scalar(select(func.count(AuditEvent.id))) == 0
        await engine.dispose()

    asyncio.run(scenario())


def test_generation_request_idempotency_and_cancellation_are_atomically_audited():
    async def scenario() -> None:
        tenant_id = "atomic-generation"
        engine, session_factory, actor_id = await _database(
            tenant_id, "atomic-generation-user"
        )
        version = await _template(TemplateRepository(session_factory), tenant_id)
        jobs = GenerationJobRepository(session_factory)
        request = dict(
            tenant_id=tenant_id,
            template_version_id=version.id,
            request_id="generation-create",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="atomic-key",
        )
        job, created = await jobs.create_or_get(
            **request,
            audit=AuditContext(
                request_id="generation-create",
                actor_id=actor_id,
                action="generation.requested",
                resource_type="generation_job",
                outcome="accepted",
            ),
        )
        assert created is True
        same_job, created = await jobs.create_or_get(
            **{**request, "request_id": "generation-replay"},
            audit=AuditContext(
                request_id="generation-replay",
                actor_id=actor_id,
                action="generation.requested",
                resource_type="generation_job",
                outcome="accepted",
            ),
        )
        assert same_job.id == job.id
        assert created is False
        canceled, changed = await jobs.cancel(
            tenant_id,
            job.id,
            audit=AuditContext(
                request_id="generation-cancel",
                actor_id=actor_id,
                action="generation.canceled",
                resource_type="generation_job",
                outcome="success",
            ),
        )
        assert canceled.status == "canceled"
        assert changed is True
        _canceled, changed = await jobs.cancel(
            tenant_id,
            job.id,
            audit=AuditContext(
                request_id="generation-cancel-replay",
                actor_id=actor_id,
                action="generation.canceled",
                resource_type="generation_job",
                outcome="success",
            ),
        )
        assert changed is False

        async with session_factory() as session:
            requested = list(
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.resource_id == job.id,
                            AuditEvent.action == "generation.requested",
                        )
                    )
                ).scalars()
            )
            canceled_events = list(
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.resource_id == job.id,
                            AuditEvent.action == "generation.canceled",
                        )
                    )
                ).scalars()
            )
            outbox = (
                await session.execute(select(JobOutbox).where(JobOutbox.job_id == job.id))
            ).scalar_one()
        assert {event.metadata_json["created"] for event in requested} == {True, False}
        assert {event.outcome for event in canceled_events} == {
            "success",
            "already_canceled",
        }
        assert outbox.status == "canceled"
        await engine.dispose()

    asyncio.run(scenario())


def test_terminal_job_and_artifact_mutations_roll_back_when_audit_fails():
    async def scenario() -> None:
        tenant_id = "atomic-terminal"
        engine, session_factory, actor_id = await _database(
            tenant_id, "atomic-terminal-user"
        )
        version = await _template(TemplateRepository(session_factory), tenant_id)
        jobs = GenerationJobRepository(session_factory)
        job, _ = await jobs.create_or_get(
            tenant_id=tenant_id,
            template_version_id=version.id,
            request_id="terminal-request",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="terminal-key",
        )
        running, claimed = await jobs.claim_running(
            job.id, "terminal-lease", stale_after_seconds=300
        )
        assert claimed is True
        assert running.status == "running"

        with pytest.raises(IntegrityError):
            await jobs.mark_succeeded(
                job_id=job.id,
                tenant_id=tenant_id,
                object_key="artifacts/terminal.docx",
                filename="terminal.docx",
                content_type="application/octet-stream",
                sha256="e" * 64,
                size_bytes=10,
                lease_token="terminal-lease",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                audit=AuditContext(
                    request_id="terminal-bad-audit",
                    actor_id="missing-user",
                    action="generation.succeeded",
                    resource_type="generation_job",
                    outcome="success",
                ),
            )
        async with session_factory() as session:
            persisted = await session.get(GenerationJob, job.id)
            assert persisted is not None
            assert persisted.status == "running"
            assert persisted.artifact_id is None
            assert await session.scalar(select(func.count(Artifact.id))) == 0

        succeeded, artifact = await jobs.mark_succeeded(
            job_id=job.id,
            tenant_id=tenant_id,
            object_key="artifacts/terminal.docx",
            filename="terminal.docx",
            content_type="application/octet-stream",
            sha256="e" * 64,
            size_bytes=10,
            lease_token="terminal-lease",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            audit=AuditContext(
                request_id="terminal-good-audit",
                actor_id=actor_id,
                action="generation.succeeded",
                resource_type="generation_job",
                outcome="success",
            ),
        )
        assert succeeded.status == "succeeded"

        cleanup_claim_token = "terminal-cleanup-claim"
        claimed_artifacts = await jobs.claim_expired_artifacts(
            claim_token=cleanup_claim_token,
            limit=10,
            lease_seconds=30,
        )
        assert [item.id for item in claimed_artifacts] == [artifact.id]

        with pytest.raises(IntegrityError):
            await jobs.mark_artifact_deleted(
                artifact.id,
                tenant_id,
                claim_token=cleanup_claim_token,
                audit=AuditContext(
                    request_id="delete-bad-audit",
                    actor_id="missing-user",
                    action="artifact.expired",
                    resource_type="artifact",
                    outcome="deleted",
                ),
            )
        async with session_factory() as session:
            persisted_artifact = await session.get(Artifact, artifact.id)
            assert persisted_artifact is not None
            assert persisted_artifact.deleted_at is None

        assert await jobs.mark_artifact_deleted(
            artifact.id,
            tenant_id,
            claim_token=cleanup_claim_token,
            audit=AuditContext(
                request_id="delete-good-audit",
                actor_id=actor_id,
                action="artifact.expired",
                resource_type="artifact",
                outcome="deleted",
            ),
        )
        async with session_factory() as session:
            actions = set(
                (
                    await session.execute(
                        select(AuditEvent.action).where(
                            AuditEvent.resource_id.in_([job.id, artifact.id])
                        )
                    )
                ).scalars()
            )
        assert actions == {"generation.succeeded", "artifact.expired"}
        await engine.dispose()

    asyncio.run(scenario())


def test_image_asset_only_retention_deletes_unreferenced_object_and_audits(tmp_path):
    async def scenario() -> None:
        tenant_id = "atomic-image-retention"
        engine, session_factory, _actor_id = await _database(
            tenant_id, "atomic-image-retention-user"
        )
        images = ImageAssetRepository(session_factory)
        store = LocalObjectStore(tmp_path / "objects")
        object_key = "tenants/atomic-image-retention/image-assets/expired.bin"
        store.put(object_key, b"image", "image/png")
        asset = await images.create(
            tenant_id=tenant_id,
            object_key=object_key,
            content_type="image/png",
            sha256="f" * 64,
            size_bytes=5,
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        runtime = SimpleNamespace(
            settings=SimpleNamespace(
                artifact_retention_days=None,
                image_asset_cleanup_enabled=True,
                artifact_cleanup_batch_size=10,
                artifact_cleanup_lease_seconds=30,
                queue_stream="reportflow:generation",
            ),
            jobs=GenerationJobRepository(session_factory),
            image_assets=images,
            object_store=store,
        )

        assert await ArtifactCleanupService(runtime).run_once() == 1
        assert not store.exists(object_key)
        async with session_factory() as session:
            tombstone = await session.get(ImageAsset, asset.id)
            assert tombstone is not None
            assert tombstone.deleted_at is not None
            assert tombstone.cleanup_claimed_at is None
            audit = (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.resource_id == asset.id,
                        AuditEvent.action == "image_asset.expired",
                    )
                )
            ).scalar_one()
        assert audit.outcome == "deleted"
        assert audit.metadata_json == {"retention_cleanup": True}
        await engine.dispose()

    asyncio.run(scenario())


def test_cleanup_claim_tokens_fence_stale_artifact_and_image_owners():
    async def scenario() -> None:
        tenant_id = "cleanup-claim-fencing"
        engine, session_factory, actor_id = await _database(
            tenant_id, "cleanup-claim-user"
        )
        templates = TemplateRepository(session_factory)
        version = await _template(templates, tenant_id)
        jobs = GenerationJobRepository(session_factory)
        base_time = datetime.now(timezone.utc)
        job, _ = await jobs.create_or_get(
            tenant_id=tenant_id,
            template_version_id=version.id,
            request_id="cleanup-claim-job",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cleanup-claim-job",
        )
        running, claimed = await jobs.claim_running(
            job.id,
            "cleanup-job-lease",
            stale_after_seconds=300,
        )
        assert claimed is True
        _job, artifact = await jobs.mark_succeeded(
            job_id=running.id,
            tenant_id=tenant_id,
            object_key="artifacts/claim.docx",
            filename="claim.docx",
            content_type="application/octet-stream",
            sha256="1" * 64,
            size_bytes=10,
            lease_token="cleanup-job-lease",
            expires_at=base_time - timedelta(seconds=1),
        )
        images = ImageAssetRepository(session_factory)
        image = await images.create(
            tenant_id=tenant_id,
            object_key="images/claim.png",
            content_type="image/png",
            sha256="2" * 64,
            size_bytes=10,
            expires_at=base_time - timedelta(seconds=1),
        )

        first_artifacts = await jobs.claim_expired_artifacts(
            claim_token="artifact-owner-one",
            limit=10,
            now=base_time,
            lease_seconds=30,
        )
        assert [item.id for item in first_artifacts] == [artifact.id]
        assert await jobs.claim_expired_artifacts(
            claim_token="artifact-owner-two",
            limit=10,
            now=base_time + timedelta(seconds=29),
            lease_seconds=30,
        ) == []
        assert await jobs.renew_artifact_cleanup_claim(
            artifact.id,
            tenant_id,
            claim_token="artifact-owner-one",
            now=base_time + timedelta(seconds=20),
        )
        assert await jobs.claim_expired_artifacts(
            claim_token="artifact-owner-two",
            limit=10,
            now=base_time + timedelta(seconds=49),
            lease_seconds=30,
        ) == []
        reclaimed_artifacts = await jobs.claim_expired_artifacts(
            claim_token="artifact-owner-two",
            limit=10,
            now=base_time + timedelta(seconds=51),
            lease_seconds=30,
        )
        assert [item.id for item in reclaimed_artifacts] == [artifact.id]
        assert not await jobs.renew_artifact_cleanup_claim(
            artifact.id,
            tenant_id,
            claim_token="artifact-owner-one",
        )
        assert not await jobs.mark_artifact_deleted(
            artifact.id,
            tenant_id,
            claim_token="artifact-owner-one",
        )
        assert await jobs.mark_artifact_deleted(
            artifact.id,
            tenant_id,
            claim_token="artifact-owner-two",
            now=base_time + timedelta(seconds=51),
            audit=AuditContext(
                request_id="artifact-cleanup-owner-two",
                actor_id=actor_id,
                action="artifact.expired",
                resource_type="artifact",
                outcome="deleted",
            ),
        )

        first_images = await images.claim_expired_unreferenced(
            claim_token="image-owner-one",
            limit=10,
            now=base_time,
            lease_seconds=30,
        )
        assert [item.id for item in first_images] == [image.id]
        reclaimed_images = await images.claim_expired_unreferenced(
            claim_token="image-owner-two",
            limit=10,
            now=base_time + timedelta(seconds=31),
            lease_seconds=30,
        )
        assert [item.id for item in reclaimed_images] == [image.id]
        assert not await images.mark_deleted(
            image.id,
            tenant_id,
            claim_token="image-owner-one",
        )
        assert await images.mark_deleted(
            image.id,
            tenant_id,
            claim_token="image-owner-two",
            now=base_time + timedelta(seconds=31),
            audit=AuditContext(
                request_id="image-cleanup-owner-two",
                actor_id=actor_id,
                action="image_asset.expired",
                resource_type="image_asset",
                outcome="deleted",
            ),
        )

        async with session_factory() as session:
            persisted_artifact = await session.get(Artifact, artifact.id)
            persisted_image = await session.get(ImageAsset, image.id)
            assert persisted_artifact is not None
            assert persisted_artifact.deleted_at is not None
            assert persisted_artifact.cleanup_claim_token is None
            assert persisted_image is not None
            assert persisted_image.deleted_at is not None
            assert persisted_image.cleanup_claim_token is None
        await engine.dispose()

    asyncio.run(scenario())


def test_artifact_cleanup_releases_claim_after_object_delete_failure(tmp_path):
    async def scenario() -> None:
        tenant_id = "cleanup-release"
        engine, session_factory, _actor_id = await _database(
            tenant_id, "cleanup-release-user"
        )
        version = await _template(TemplateRepository(session_factory), tenant_id)
        jobs = GenerationJobRepository(session_factory)
        job, _ = await jobs.create_or_get(
            tenant_id=tenant_id,
            template_version_id=version.id,
            request_id="cleanup-release-job",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cleanup-release-job",
        )
        running, claimed = await jobs.claim_running(
            job.id,
            "cleanup-release-lease",
            stale_after_seconds=300,
        )
        assert claimed is True
        _job, artifact = await jobs.mark_succeeded(
            job_id=running.id,
            tenant_id=tenant_id,
            object_key="artifacts/delete-fails.docx",
            filename="delete-fails.docx",
            content_type="application/octet-stream",
            sha256="3" * 64,
            size_bytes=10,
            lease_token="cleanup-release-lease",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        class FailingStore:
            def delete(self, _key):
                raise RuntimeError("delete failed")

        runtime = SimpleNamespace(
            settings=SimpleNamespace(
                artifact_retention_days=90,
                image_asset_cleanup_enabled=False,
                artifact_cleanup_batch_size=10,
                artifact_cleanup_lease_seconds=300,
                queue_stream="reportflow:generation",
            ),
            jobs=jobs,
            object_store=FailingStore(),
        )
        assert await ArtifactCleanupService(runtime).run_once() == 0
        async with session_factory() as session:
            persisted = await session.get(Artifact, artifact.id)
            assert persisted is not None
            assert persisted.deleted_at is None
            assert persisted.cleanup_claimed_at is None
            assert persisted.cleanup_claim_token is None
        await engine.dispose()

    asyncio.run(scenario())
