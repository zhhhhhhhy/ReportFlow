from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from reportflow.auth import Principal
from reportflow.artifact_cleanup import ArtifactCleanupService
from reportflow.db import (
    Artifact,
    AuditEvent,
    Base,
    GenerationJob,
    GenerationJobImageAsset,
    ImageAsset,
    JobOutbox,
    Membership,
    Tenant,
    User,
    create_engine_and_session,
)
from reportflow.generation_worker import GenerationProcessor, OutboxDispatcher
from reportflow.jobs import JobMessage
from reportflow.repositories import (
    CapacityExceeded,
    GenerationJobRepository,
    IdentityNotProvisioned,
    IdentityRepository,
    JobLeaseLost,
    RecordNotFound,
    RepositoryError,
    TemplateRepository,
    _global_capacity_lock_statement,
    _tenant_capacity_lock_statement,
)
from reportflow.queue import QueueError, RedisStreamQueue, RedisStreamWorker
from reportflow.storage import LocalObjectStore


def test_rediss_enforces_certificate_and_hostname_validation(monkeypatch):
    import redis.asyncio

    calls: list[tuple[str, dict]] = []
    fake = SimpleNamespace()

    def fake_from_url(url, **kwargs):
        calls.append((url, kwargs))
        return fake

    monkeypatch.setattr(redis.asyncio.Redis, "from_url", fake_from_url)
    secure = RedisStreamQueue(
        "rediss://redis.example:6380/0",
        "secure-stream",
        "secure-group",
        "secure-consumer",
    )
    plain = RedisStreamQueue(
        "redis://redis:6379/0",
        "plain-stream",
        "plain-group",
        "plain-consumer",
    )

    assert secure.redis is fake
    assert plain.redis is fake
    assert calls[0][1]["ssl_cert_reqs"] == "required"
    assert calls[0][1]["ssl_check_hostname"] is True
    assert "ssl_cert_reqs" not in calls[1][1]
    assert "ssl_check_hostname" not in calls[1][1]
    with pytest.raises(QueueError, match="不能通过 URL 覆盖"):
        RedisStreamQueue(
            "rediss://redis.example:6380/0?ssl_check_hostname=false",
            "unsafe-stream",
            "unsafe-group",
            "unsafe-consumer",
        )



def test_identity_repository_requires_preprovisioned_membership():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        repository = IdentityRepository(session_factory, allow_auto_provision=True)
        await repository.ensure_principal(
            Principal(subject="configured-user", tenant_id="configured-tenant", roles=("member",))
        )
        locked_repository = IdentityRepository(session_factory, allow_auto_provision=False)
        user_id = await locked_repository.ensure_principal(
            Principal(subject="configured-user", tenant_id="configured-tenant", roles=("admin",))
        )
        assert await locked_repository.effective_roles("configured-tenant", user_id) == ("member",)
        with pytest.raises(IdentityNotProvisioned):
            await locked_repository.ensure_principal(
                Principal(subject="unprovisioned-user", tenant_id="unprovisioned-tenant")
            )
        await engine.dispose()

    asyncio.run(scenario())


def test_database_state_constraints_reject_invalid_membership_role():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with session_factory() as session:
            session.add(Tenant(id="constraint-tenant", name="constraint"))
            session.add(User(id="constraint-user", subject="constraint-user"))
            await session.commit()
            session.add(
                Membership(
                    tenant_id="constraint-tenant",
                    user_id="constraint-user",
                    role="owner",
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()

        await engine.dispose()

    asyncio.run(scenario())



def test_generation_job_cancellation_is_idempotent_and_fences_running_worker():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="cancel-user", tenant_id="cancel-tenant", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="cancel-tenant",
            name="cancel-report",
            original_filename="cancel.docx",
            original_object_key="templates/cancel.docx",
            original_sha256="a" * 64,
            original_size_bytes=10,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        async with session_factory() as session:
            asset = ImageAsset(
                tenant_id="cancel-tenant",
                object_key="images/cancel.png",
                content_type="image/png",
                sha256="b" * 64,
                size_bytes=1,
            )
            session.add(asset)
            await session.commit()
            await session.refresh(asset)
            asset_id = asset.id

        repository = GenerationJobRepository(session_factory)
        queued, _ = await repository.create_or_get(
            tenant_id="cancel-tenant",
            template_version_id=version.id,
            request_id="cancel-request-1",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cancel-key-1",
            image_asset_ids=[asset_id],
            max_active_jobs_per_tenant=1,
        )

        canceled, changed = await repository.cancel("cancel-tenant", queued.id)
        assert changed is True
        assert canceled.status == "canceled"
        assert canceled.canceled_at is not None
        assert canceled.error_code == "GENERATION_CANCELED"
        assert canceled.lease_token is None
        assert canceled.lease_expires_at is None
        repeated, changed_again = await repository.cancel("cancel-tenant", queued.id)
        assert changed_again is False
        assert repeated.canceled_at == canceled.canceled_at
        with pytest.raises(RecordNotFound):
            await repository.cancel("other-tenant", queued.id)
        unclaimable, claimed = await repository.claim_running(
            queued.id,
            lease_token="must-not-claim",
        )
        assert claimed is False
        assert unclaimable.status == "canceled"
        async with session_factory() as session:
            outbox = (
                await session.execute(
                    select(JobOutbox).where(JobOutbox.job_id == queued.id)
                )
            ).scalar_one()
            assert outbox.status == "canceled"
            outbox_id = outbox.id
            relation = await session.get(
                GenerationJobImageAsset,
                {"job_id": queued.id, "asset_id": asset_id},
            )
            assert relation is None

        await repository.mark_outbox_failed(outbox_id, "late publisher failure")
        async with session_factory() as session:
            outbox = await session.get(JobOutbox, outbox_id)
            assert outbox.status == "canceled"
        await repository.mark_outbox_published(outbox_id, "late-published-message")
        async with session_factory() as session:
            outbox = await session.get(JobOutbox, outbox_id)
            assert outbox.status == "published"
            assert outbox.published_message_id == "late-published-message"

        running, _ = await repository.create_or_get(
            tenant_id="cancel-tenant",
            template_version_id=version.id,
            request_id="cancel-request-2",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cancel-key-2",
            max_active_jobs_per_tenant=1,
        )
        running, claimed = await repository.claim_running(
            running.id,
            lease_token="running-owner",
        )
        assert claimed is True
        canceled_running, changed = await repository.cancel(
            "cancel-tenant",
            running.id,
        )
        assert changed is True
        assert canceled_running.status == "canceled"
        assert await repository.heartbeat_running(
            running.id,
            "running-owner",
            lease_seconds=300,
        ) is False
        with pytest.raises(JobLeaseLost):
            await repository.mark_failed(
                running.id,
                error_code="STALE_OWNER",
                error_message="must be fenced",
                retryable=False,
                lease_token="running-owner",
            )

        terminal, _ = await repository.create_or_get(
            tenant_id="cancel-tenant",
            template_version_id=version.id,
            request_id="cancel-request-3",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cancel-key-3",
            max_active_jobs_per_tenant=1,
        )
        async with session_factory() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == terminal.id)
                .values(status="failed_final")
            )
            await session.commit()
        with pytest.raises(RepositoryError, match="终态"):
            await repository.cancel("cancel-tenant", terminal.id)

        await engine.dispose()

    asyncio.run(scenario())


def test_capacity_guard_uses_postgresql_transaction_advisory_locks():
    tenant_statement = _tenant_capacity_lock_statement("tenant-a")
    tenant_sql = str(tenant_statement.compile(dialect=postgresql.dialect()))
    global_sql = str(
        _global_capacity_lock_statement().compile(dialect=postgresql.dialect())
    )
    assert "pg_advisory_xact_lock" in tenant_sql
    assert "pg_advisory_xact_lock" in global_sql
    assert tenant_statement.compile().params["lock_key"] == (
        _tenant_capacity_lock_statement("tenant-a").compile().params["lock_key"]
    )
    assert tenant_statement.compile().params["lock_key"] != (
        _tenant_capacity_lock_statement("tenant-b").compile().params["lock_key"]
    )


def test_tenant_active_job_capacity_preserves_idempotent_replay():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="capacity-user", tenant_id="capacity-tenant", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="capacity-tenant",
            name="capacity-report",
            original_filename="capacity.docx",
            original_object_key="templates/capacity.docx",
            original_sha256="c" * 64,
            original_size_bytes=10,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        repository = GenerationJobRepository(session_factory)
        first, created = await repository.create_or_get(
            tenant_id="capacity-tenant",
            template_version_id=version.id,
            request_id="capacity-request-1",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="capacity-key-1",
            max_active_jobs_per_tenant=1,
        )
        replay, replay_created = await repository.create_or_get(
            tenant_id="capacity-tenant",
            template_version_id=version.id,
            request_id="capacity-request-replay",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="capacity-key-1",
            max_active_jobs_per_tenant=1,
        )
        assert created is True
        assert replay_created is False
        assert replay.id == first.id

        with pytest.raises(CapacityExceeded) as tenant_limit:
            await repository.create_or_get(
                tenant_id="capacity-tenant",
                template_version_id=version.id,
                request_id="capacity-request-2",
                form_data={},
                form_schema_snapshot={},
                annotation_snapshot=[],
                idempotency_key="capacity-key-2",
                max_active_jobs_per_tenant=1,
            )
        assert tenant_limit.value.reason == "tenant_active_jobs"

        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="global-user", tenant_id="global-tenant", roles=("member",))
        )
        global_version = await TemplateRepository(session_factory).create_version(
            tenant_id="global-tenant",
            name="global-report",
            original_filename="global.docx",
            original_object_key="templates/global.docx",
            original_sha256="g" * 64,
            original_size_bytes=10,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        with pytest.raises(CapacityExceeded) as global_limit:
            await repository.create_or_get(
                tenant_id="global-tenant",
                template_version_id=global_version.id,
                request_id="global-request-1",
                form_data={},
                form_schema_snapshot={},
                annotation_snapshot=[],
                idempotency_key="global-key-1",
                max_active_jobs_per_tenant=100,
                max_active_jobs_global=1,
            )
        assert global_limit.value.reason == "global_active_jobs"

        first, claimed = await repository.claim_running(
            first.id, "capacity-first", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            first.id,
            error_code="CANCELED_FOR_TEST",
            error_message="capacity released",
            retryable=False,
            lease_token="capacity-first",
        )
        global_job, global_created = await repository.create_or_get(
            tenant_id="global-tenant",
            template_version_id=global_version.id,
            request_id="global-request-1",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="global-key-1",
            max_active_jobs_per_tenant=100,
            max_active_jobs_global=1,
        )
        assert global_created is True
        global_job, claimed = await repository.claim_running(
            global_job.id, "capacity-global", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            global_job.id,
            error_code="CANCELED_FOR_TEST",
            error_message="global capacity released",
            retryable=False,
            lease_token="capacity-global",
        )

        second, second_created = await repository.create_or_get(
            tenant_id="capacity-tenant",
            template_version_id=version.id,
            request_id="capacity-request-2",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="capacity-key-2",
            max_active_jobs_per_tenant=1,
        )
        assert second_created is True
        assert second.id != first.id
        await engine.dispose()

    asyncio.run(scenario())


def test_generation_job_lease_heartbeat_and_stale_token_are_fenced():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="lease-user", tenant_id="lease-tenant", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="lease-tenant",
            name="lease-report",
            original_filename="lease.docx",
            original_object_key="templates/lease.docx",
            original_sha256="a" * 64,
            original_size_bytes=1,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        repository = GenerationJobRepository(session_factory)
        job, _ = await repository.create_or_get(
            tenant_id="lease-tenant",
            template_version_id=version.id,
            request_id="lease-request",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="lease-key",
        )
        first, claimed = await repository.claim_running(job.id, "lease-first", 300)
        assert claimed is True
        assert first.lease_token == "lease-first"
        async with session_factory() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == job.id)
                .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=10))
            )
            await session.commit()
        assert await repository.heartbeat_running(job.id, "lease-first", 300) is True
        assert (await repository.operational_metrics())["oldest_active_age_seconds"] >= 590
        _, claimed = await repository.claim_running(job.id, "lease-second", 300)
        assert claimed is False
        with pytest.raises(JobLeaseLost):
            await repository.mark_failed(
                job.id,
                "STALE",
                "stale token",
                retryable=False,
                lease_token="wrong-token",
            )

        async with session_factory() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == job.id)
                .values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
            )
            await session.commit()

        second, claimed = await repository.claim_running(job.id, "lease-second", 300)
        assert claimed is True
        assert second.attempts == 2
        assert await repository.heartbeat_running(job.id, "lease-first", 300) is False
        with pytest.raises(JobLeaseLost):
            await repository.mark_succeeded(
                job_id=job.id,
                tenant_id="lease-tenant",
                object_key="stale/artifact.docx",
                filename="stale.docx",
                content_type="application/octet-stream",
                sha256="b" * 64,
                size_bytes=1,
                lease_token="lease-first",
            )
        terminal = await repository.mark_failed(
            job.id,
            "EXPECTED",
            "second owner terminal",
            retryable=False,
            lease_token="lease-second",
        )
        assert terminal.lease_token is None
        assert terminal.lease_expires_at is None
        await engine.dispose()

    asyncio.run(scenario())


def test_generation_processor_marks_lease_lost_when_heartbeat_is_rejected():
    class Jobs:
        def __init__(self):
            self.calls = 0

        async def heartbeat_running(self, job_id, lease_token, lease_seconds):
            self.calls += 1
            return self.calls < 2

        async def get_by_id(self, job_id):
            return SimpleNamespace(status="running")

    jobs = Jobs()
    processor = GenerationProcessor.__new__(GenerationProcessor)
    processor.runtime = SimpleNamespace(
        jobs=jobs,
        settings=SimpleNamespace(
            job_lease_heartbeat_seconds=0.01,
            job_stale_seconds=60,
        ),
    )

    async def scenario() -> None:
        stop = asyncio.Event()
        lost = asyncio.Event()
        canceled = asyncio.Event()
        await asyncio.wait_for(
            processor._lease_heartbeat(
                "job",
                "token",
                stop,
                lost,
                canceled,
            ),
            timeout=1,
        )
        assert lost.is_set()
        assert not canceled.is_set()
        assert jobs.calls == 2

    asyncio.run(scenario())


def test_generation_processor_classifies_cancellation_without_lease_alert():
    class Jobs:
        async def heartbeat_running(self, job_id, lease_token, lease_seconds):
            return False

        async def get_by_id(self, job_id):
            return SimpleNamespace(status="canceled")

    processor = GenerationProcessor.__new__(GenerationProcessor)
    processor.runtime = SimpleNamespace(
        jobs=Jobs(),
        settings=SimpleNamespace(
            job_lease_heartbeat_seconds=0.01,
            job_stale_seconds=60,
        ),
    )

    async def scenario() -> None:
        stop = asyncio.Event()
        lost = asyncio.Event()
        canceled = asyncio.Event()
        await asyncio.wait_for(
            processor._lease_heartbeat(
                "job",
                "token",
                stop,
                lost,
                canceled,
            ),
            timeout=1,
        )
        assert lost.is_set()
        assert canceled.is_set()

    asyncio.run(scenario())


def test_queue_depth_reports_consumer_group_lag():
    class FakeRedis:
        async def xgroup_create(self, **_kwargs):
            return True

        async def xinfo_groups(self, stream):
            assert stream == "stream"
            return [
                {"name": "other", "lag": 99},
                {"name": "group", "lag": 12},
            ]

        async def xlen(self, _stream):
            raise AssertionError("xlen fallback must not be used when Redis reports lag")

    queue = object.__new__(RedisStreamQueue)
    queue.redis = FakeRedis()
    queue.stream = "stream"
    queue.group = "group"

    assert asyncio.run(queue.depth()) == 12


def test_queue_pending_count_supports_redis_summary_shapes():
    class FakeRedis:
        async def xpending(self, stream, group):
            assert stream == "stream"
            assert group == "group"
            return {"pending": 7}

    queue = object.__new__(RedisStreamQueue)
    queue.redis = FakeRedis()
    queue.stream = "stream"
    queue.group = "group"

    async def scenario():
        assert await queue.pending_count() == 7

    asyncio.run(scenario())


def test_dead_letter_transaction_acknowledges_only_after_dlq_write():
    class FakePipeline:
        def __init__(self):
            self.operations = []

        def xadd(self, *args, **kwargs):
            self.operations.append(("xadd", args, kwargs))
            return self

        def xack(self, *args, **kwargs):
            self.operations.append(("xack", args, kwargs))
            return self

        def xdel(self, *args, **kwargs):
            self.operations.append(("xdel", args, kwargs))
            return self

        async def execute(self):
            return ["dlq-1", 1, 1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class FakeRedis:
        def __init__(self):
            self.transaction = FakePipeline()

        def pipeline(self, transaction=True):
            assert transaction is True
            return self.transaction

    queue = object.__new__(RedisStreamQueue)
    queue.redis = FakeRedis()
    queue.stream = "source"
    queue.group = "workers"
    queue.dead_letter_stream = "dead"
    queue.dead_letter_maxlen = 100

    async def scenario():
        result = await queue.dead_letter(
            "1-0",
            {"job_id": "job-1", "kind": "generate_report"},
            "handler",
        )
        assert result == "dlq-1"
        operations = queue.redis.transaction.operations
        assert [item[0] for item in operations] == ["xadd", "xack", "xdel"]
        assert operations[0][1][0] == "dead"
        assert operations[1][1] == ("source", "workers", "1-0")
        assert operations[2][1] == ("source", "1-0")

    asyncio.run(scenario())


def test_dead_letter_failure_does_not_ack_outside_transaction():
    class FailingPipeline:
        def __init__(self):
            self.operations = []

        def xadd(self, *args, **kwargs):
            self.operations.append("xadd")
            return self

        def xack(self, *args, **kwargs):
            self.operations.append("xack")
            return self

        def xdel(self, *args, **kwargs):
            self.operations.append("xdel")
            return self

        async def execute(self):
            raise RuntimeError("redis unavailable")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class FakeRedis:
        def __init__(self):
            self.transaction = FailingPipeline()

        def pipeline(self, transaction=True):
            return self.transaction

    queue = object.__new__(RedisStreamQueue)
    queue.redis = FakeRedis()
    queue.stream = "source"
    queue.group = "workers"
    queue.dead_letter_stream = "dead"
    queue.dead_letter_maxlen = 100

    async def scenario():
        with pytest.raises(QueueError):
            await queue.dead_letter("1-0", {"job_id": "job-1"}, "handler")
        assert queue.redis.transaction.operations == ["xadd", "xack", "xdel"]

    asyncio.run(scenario())


def test_acknowledge_atomically_removes_source_message():
    class FakePipeline:
        def __init__(self):
            self.operations = []

        def xack(self, *args):
            self.operations.append(("xack", args))
            return self

        def xdel(self, *args):
            self.operations.append(("xdel", args))
            return self

        async def execute(self):
            return [1, 1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class FakeRedis:
        def __init__(self):
            self.transaction = FakePipeline()

        def pipeline(self, transaction=True):
            assert transaction is True
            return self.transaction

    queue = object.__new__(RedisStreamQueue)
    queue.redis = FakeRedis()
    queue.stream = "source"
    queue.group = "workers"
    asyncio.run(queue.acknowledge("1-0"))
    assert queue.redis.transaction.operations == [
        ("xack", ("source", "workers", "1-0")),
        ("xdel", ("source", "1-0")),
    ]


def test_worker_moves_repeated_handler_failure_to_dead_letter():
    message = JobMessage(message_id="1-0", job_id="job-1")

    class FakeQueue:
        max_delivery_attempts = 2

        async def reclaim_idle(self, count=10):
            return []

        async def read(self, count=10, block_ms=5000):
            return [message]

        async def delivery_count(self, message_id):
            assert message_id == "1-0"
            return 2

        async def dead_letter(self, message_id, values, reason):
            assert message_id == "1-0"
            assert values["job_id"] == "job-1"
            assert reason == "handler"
            return "dlq-1"

        async def acknowledge(self, message_id):
            raise AssertionError("dead-lettered message must not be acknowledged again")

    async def handler(_message):
        raise RuntimeError("poison")

    async def scenario():
        assert await RedisStreamWorker(FakeQueue(), handler).run_once() == 1

    asyncio.run(scenario())


def test_worker_leaves_deferred_active_message_pending():
    message = JobMessage(message_id="1-1", job_id="job-active")

    class FakeQueue:
        max_delivery_attempts = 2

        def __init__(self):
            self.acknowledged = []

        async def reclaim_idle(self, count=10):
            return []

        async def read(self, count=10, block_ms=5000):
            return [message]

        async def acknowledge(self, message_id):
            self.acknowledged.append(message_id)

    queue = FakeQueue()

    async def handler(_message):
        return False

    async def scenario():
        assert await RedisStreamWorker(queue, handler).run_once() == 1

    asyncio.run(scenario())
    assert queue.acknowledged == []


def test_generation_processor_defers_active_running_job():
    class ActiveJobs:
        async def claim_running(
            self, job_id: str, lease_token: str, stale_after_seconds: int
        ):
            return SimpleNamespace(status="running"), False

    async def scenario():
        runtime = SimpleNamespace(
            jobs=ActiveJobs(),
            settings=SimpleNamespace(job_stale_seconds=60),
        )
        assert await GenerationProcessor(runtime).handle(
            JobMessage(message_id="active-message", job_id="active-job")
        ) is False

    asyncio.run(scenario())


def test_generation_job_and_outbox_commit_together():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="bootstrap-user", tenant_id="tenant-a", roles=("member",))
        )
        template_repository = TemplateRepository(session_factory)
        first_version = await template_repository.create_version(
            tenant_id="tenant-a",
            name="report",
            original_filename="report.docx",
            original_object_key="templates/1.docx",
            original_sha256="a" * 64,
            original_size_bytes=10,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        second_version = await template_repository.create_version(
            tenant_id="tenant-a",
            name="report",
            original_filename="report-v2.docx",
            original_object_key="templates/2.docx",
            original_sha256="b" * 64,
            original_size_bytes=11,
            parsed_document={},
            annotations=[],
            form_schema={},
            template_id=first_version.template_id,
        )
        assert first_version.version == 1
        assert second_version.template_id == first_version.template_id
        assert second_version.version == 2

        identity = IdentityRepository(session_factory)
        principal = Principal(
            subject="user-a",
            tenant_id="tenant-a",
            roles=("editor",),
            email="user@example.com",
        )
        user_id = await identity.ensure_principal(principal)
        same_user_id = await identity.ensure_principal(principal)
        assert user_id == same_user_id
        async with session_factory() as session:
            assert await session.get(Tenant, "tenant-a") is not None
            assert await session.get(User, user_id) is not None
            membership = await session.get(Membership, ("tenant-a", user_id))
            assert membership is not None
            assert membership.role == "editor"

        repository = GenerationJobRepository(session_factory)
        job, created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id=first_version.id,
            request_id="request-a",
            form_data={"company_name": "demo"},
            form_schema_snapshot={"fields": []},
            annotation_snapshot=[],
            idempotency_key="key-a",
        )
        duplicate, duplicate_created = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id=first_version.id,
            request_id="request-b",
            form_data={"company_name": "demo"},
            form_schema_snapshot={"fields": []},
            annotation_snapshot=[],
            idempotency_key="key-a",
        )

        assert created is True
        assert duplicate_created is False
        assert duplicate.id == job.id

        events = await repository.claim_outbox_batch(limit=10, lease_seconds=60)
        assert len(events) == 1
        assert events[0].job_id == job.id

        await repository.mark_outbox_published(events[0].id, "redis-message-1")
        assert await repository.claim_outbox_batch(limit=10, lease_seconds=60) == []

        job, claimed = await repository.claim_running(
            job.id, "job-first-attempt", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            job.id,
            error_code="TEMPORARY",
            error_message="published message failed after worker claim",
            retryable=True,
            lease_token="job-first-attempt",
        )
        async with session_factory() as session:
            republished = await session.get(JobOutbox, events[0].id)
            assert republished is not None
            assert republished.status == "pending"

        retry_job, _ = await repository.create_or_get(
            tenant_id="tenant-a",
            template_version_id=first_version.id,
            request_id="request-c",
            form_data={"company_name": "retry"},
            form_schema_snapshot={"fields": []},
            annotation_snapshot=[],
            idempotency_key="key-retry",
        )
        retry_events = await repository.claim_outbox_batch(limit=10, lease_seconds=60)
        assert len(retry_events) == 1
        retry_job, claimed = await repository.claim_running(
            retry_job.id, "retry-first-attempt", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            retry_job.id,
            error_code="TEMPORARY",
            error_message="temporary queue failure",
            retryable=True,
            lease_token="retry-first-attempt",
        )
        async with session_factory() as session:
            result = await session.get(JobOutbox, retry_events[0].id)
            assert result is not None
            assert result.status == "pending"
            assert result.locked_until is None

        operational = await repository.operational_metrics()
        assert operational["oldest_active_age_seconds"] >= 0
        assert operational["failed_final"] == 0
        assert operational["outbox_pending"] >= 1
        retry_job, claimed = await repository.claim_running(
            retry_job.id, "retry-second-attempt", stale_after_seconds=300
        )
        assert claimed is True
        await repository.mark_failed(
            retry_job.id,
            error_code="PERMANENT",
            error_message="terminal failure",
            retryable=False,
            lease_token="retry-second-attempt",
        )
        operational = await repository.operational_metrics()
        assert operational["failed_final"] == 1

        templates = TemplateRepository(session_factory)
        archived = await templates.archive_version(
            "tenant-a",
            first_version.id,
            now=datetime(2026, 8, 11, tzinfo=timezone.utc),
        )
        assert archived.status == "archived"
        assert archived.archived_at is not None
        with pytest.raises(RecordNotFound):
            await templates.get_version("tenant-a", first_version.id)
        assert (
            await templates.get_version_for_job("tenant-a", first_version.id)
        ).id == first_version.id
        active_versions = await templates.list_versions("tenant-a")
        assert first_version.id not in {item.id for item in active_versions}
        all_versions = await templates.list_versions("tenant-a", include_archived=True)
        assert first_version.id in {item.id for item in all_versions}
        with pytest.raises(RepositoryError):
            await templates.save_version_annotations(
                "tenant-a",
                first_version.id,
                annotations=[],
                form_schema={},
            )

        await engine.dispose()

    asyncio.run(scenario())


def test_expired_artifact_is_not_downloadable():
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="expiry-user", tenant_id="tenant-expiry", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="tenant-expiry",
            name="expiry",
            original_filename="expiry.docx",
            original_object_key="templates/expiry.docx",
            original_sha256="e" * 64,
            original_size_bytes=1,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        repository = GenerationJobRepository(session_factory)
        job, _ = await repository.create_or_get(
            tenant_id="tenant-expiry",
            template_version_id=version.id,
            request_id="expiry-request",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="expiry-key",
        )
        job, claimed = await repository.claim_running(
            job.id, "expiry-attempt", stale_after_seconds=300
        )
        assert claimed is True
        _, artifact = await repository.mark_succeeded(
            job_id=job.id,
            tenant_id="tenant-expiry",
            object_key="tenants/tenant-expiry/jobs/expired.docx",
            filename="expired.docx",
            content_type="application/octet-stream",
            sha256="f" * 64,
            size_bytes=1,
            lease_token="expiry-attempt",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        assert artifact.expires_at is not None
        with pytest.raises(RecordNotFound):
            await repository.get_artifact("tenant-expiry", artifact.id)
        await engine.dispose()

    asyncio.run(scenario())


def test_artifact_cleanup_deletes_object_and_keeps_tombstone(tmp_path):
    async def scenario() -> None:
        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await IdentityRepository(session_factory).ensure_principal(
            Principal(subject="cleanup-user", tenant_id="tenant-cleanup", roles=("member",))
        )
        version = await TemplateRepository(session_factory).create_version(
            tenant_id="tenant-cleanup",
            name="cleanup",
            original_filename="cleanup.docx",
            original_object_key="templates/cleanup.docx",
            original_sha256="a" * 64,
            original_size_bytes=1,
            parsed_document={},
            annotations=[],
            form_schema={},
        )
        repository = GenerationJobRepository(session_factory)
        job, _ = await repository.create_or_get(
            tenant_id="tenant-cleanup",
            template_version_id=version.id,
            request_id="cleanup-request",
            form_data={},
            form_schema_snapshot={},
            annotation_snapshot=[],
            idempotency_key="cleanup-key",
        )
        store = LocalObjectStore(tmp_path / "objects")
        object_key = "tenants/tenant-cleanup/jobs/cleanup/artifact.docx"
        store.put(object_key, b"artifact", "application/octet-stream")
        job, claimed = await repository.claim_running(
            job.id, "cleanup-attempt", stale_after_seconds=300
        )
        assert claimed is True
        _, artifact = await repository.mark_succeeded(
            job_id=job.id,
            tenant_id="tenant-cleanup",
            object_key=object_key,
            filename="cleanup.docx",
            content_type="application/octet-stream",
            sha256="b" * 64,
            size_bytes=8,
            lease_token="cleanup-attempt",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        runtime = SimpleNamespace(
            settings=SimpleNamespace(
                artifact_retention_days=90,
                artifact_cleanup_batch_size=10,
                queue_stream="reportflow:generation",
                artifact_cleanup_lease_seconds=30,
            ),
            jobs=repository,
            object_store=store,
        )
        cleaned = await ArtifactCleanupService(runtime).run_once()

        assert cleaned == 1
        assert not store.exists(object_key)
        with pytest.raises(RecordNotFound):
            await repository.get_artifact("tenant-cleanup", artifact.id)
        async with session_factory() as session:
            tombstone = await session.get(Artifact, artifact.id)
            assert tombstone is not None
            assert tombstone.deleted_at is not None
            audit = (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.resource_id == artifact.id,
                        AuditEvent.action == "artifact.expired",
                    )
                )
            ).scalar_one()
            assert audit.outcome == "deleted"
            assert audit.metadata_json == {"retention_cleanup": True}
        await engine.dispose()

    asyncio.run(scenario())


def test_artifact_cleanup_uses_redis_lease():
    class Redis:
        def __init__(self):
            self.set_args = None
            self.eval_args = None

        async def set(self, *args, **kwargs):
            self.set_args = (args, kwargs)
            return True

        async def eval(self, *args):
            self.eval_args = args
            return 1

    class Jobs:
        async def claim_expired_artifacts(
            self,
            *,
            claim_token,
            limit,
            lease_seconds,
        ):
            assert len(claim_token) == 32
            assert limit == 10
            assert lease_seconds == 30
            return []

    redis = Redis()
    runtime = SimpleNamespace(
        settings=SimpleNamespace(
            artifact_retention_days=90,
            artifact_cleanup_batch_size=10,
            artifact_cleanup_lease_seconds=30,
            queue_stream="reportflow:generation",
        ),
        queue=SimpleNamespace(redis=redis),
        jobs=Jobs(),
    )

    async def scenario() -> None:
        assert await ArtifactCleanupService(runtime).run_once_with_lease() == 0

    asyncio.run(scenario())
    assert redis.set_args[1]["nx"] is True
    assert redis.set_args[1]["ex"] == 30
    assert redis.eval_args[1] == 1


def test_generation_rolls_back_uncommitted_object():
    class Store:
        def __init__(self):
            self.deleted = []

        def delete(self, key):
            self.deleted.append(key)

    store = Store()
    processor = GenerationProcessor.__new__(GenerationProcessor)
    processor.runtime = SimpleNamespace(object_store=store)

    async def scenario() -> None:
        await processor._rollback_uncommitted_object("jobs/j1/artifact.docx", False)
        await processor._rollback_uncommitted_object("jobs/j2/artifact.docx", True)

    asyncio.run(scenario())
    assert store.deleted == ["jobs/j1/artifact.docx"]


def test_worker_discards_message_for_missing_job():
    class MissingJobs:
        async def claim_running(
            self, job_id: str, lease_token: str, stale_after_seconds: int
        ):
            raise RecordNotFound(job_id)

    async def scenario() -> None:
        runtime = SimpleNamespace(
            jobs=MissingJobs(),
            settings=SimpleNamespace(job_stale_seconds=60),
        )
        await GenerationProcessor(runtime).handle(
            JobMessage(message_id="orphan-message", job_id="deleted-job")
        )

    asyncio.run(scenario())



def test_generation_processor_fails_closed_when_pdf_conversion_is_disabled():
    job = SimpleNamespace(
        id="pdf-disabled-job",
        tenant_id="tenant-a",
        status="running",
        convert_pdf=True,
        request_id="request-a",
    )

    class Jobs:
        def __init__(self):
            self.failure = None

        async def claim_running(self, job_id, lease_token, stale_after_seconds):
            return job, True

        async def mark_failed(self, job_id, **kwargs):
            self.failure = (job_id, kwargs)

    class Audits:
        async def append(self, **kwargs):
            return None

    async def scenario():
        jobs = Jobs()
        runtime = SimpleNamespace(
            jobs=jobs,
            audits=Audits(),
            settings=SimpleNamespace(
                job_stale_seconds=300,
                job_lease_heartbeat_seconds=30,
                pdf_conversion_enabled=False,
            ),
        )
        assert await GenerationProcessor(runtime).handle(
            JobMessage(message_id="pdf-disabled", job_id=job.id)
        ) is True
        assert jobs.failure[0] == job.id
        assert jobs.failure[1]["error_code"] == "GENERATION_OUTPUT_INVALID"
        assert jobs.failure[1]["retryable"] is False
        assert jobs.failure[1]["error_message"] == "PDF 转换当前未启用"

    asyncio.run(scenario())


def test_outbox_dispatcher_does_not_persist_publisher_exception_text():
    event = SimpleNamespace(id="outbox-1", job_id="job-1", kind="generate_report")

    class Jobs:
        def __init__(self):
            self.failure = None

        async def claim_outbox_batch(self, *, limit, lease_seconds):
            assert limit == 10
            assert lease_seconds == 30
            return [event]

        async def mark_outbox_failed(self, outbox_id, error):
            self.failure = (outbox_id, error)

    class Queue:
        async def enqueue(self, job_id, *, kind):
            raise RuntimeError(
                "rediss://user:super-secret@redis.internal:6380/0"
            )

    async def scenario():
        jobs = Jobs()
        runtime = SimpleNamespace(
            jobs=jobs,
            queue=Queue(),
            settings=SimpleNamespace(
                outbox_batch_size=10,
                outbox_lease_seconds=30,
            ),
        )
        assert await OutboxDispatcher(runtime).run_once() == 1
        assert jobs.failure == ("outbox-1", "RuntimeError: publish failed")
        assert "super-secret" not in jobs.failure[1]
        assert "redis.internal" not in jobs.failure[1]

    asyncio.run(scenario())

