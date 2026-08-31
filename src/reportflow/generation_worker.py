from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import signal
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .artifact_cleanup import ArtifactCleanupService
from .db import verify_schema_revision
from .errors import (
    ArtifactValidationError,
    DocumentRenderTimeout,
    FormValidationError,
    TemplateValidationError,
)
from .image_assets import resolve_image_replacements
from .isolated_renderer import render_document_isolated
from .jobs import JobKind, JobMessage, JobStatus
from .metrics import (
    ARTIFACT_WRITE_ROLLBACK,
    DOCUMENT_RENDER_OUTCOMES,
    GENERATION_FAILED_FINAL,
    GENERATION_JOBS,
    GENERATION_LEASE_EVENTS,
    GENERATION_OLDEST_ACTIVE_AGE,
    GENERATION_STAGE_SECONDS,
    OUTBOX_EVENTS,
    OUTBOX_PENDING,
    PROCESS_INFO,
    QUEUE_DEAD_LETTER_DEPTH,
    QUEUE_DEPTH,
    QUEUE_PENDING,
    WORKER_DEPENDENCY_READY,
    start_metrics_http_server,
)
from .models import FieldAnnotation, FormSchema
from .production_service import ProductionTemplateService
from .queue import RedisStreamWorker
from .renderer import probe_pdf_converter
from .repositories import AuditContext, JobLeaseLost, RecordNotFound
from .runtime import ProductionRuntime
from .validation import validate_annotations, validate_form_data

logger = logging.getLogger(__name__)


class GenerationProcessor:
    def __init__(self, runtime: ProductionRuntime):
        self.runtime = runtime
        self.templates = ProductionTemplateService(runtime)

    async def _run_stage(self, stage: str, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        finally:
            GENERATION_STAGE_SECONDS.labels(stage).observe(time.perf_counter() - started)

    async def _rollback_uncommitted_object(
        self,
        object_key: str | None,
        metadata_committed: bool,
    ) -> None:
        if object_key is None or metadata_committed:
            return
        try:
            await asyncio.to_thread(self.runtime.object_store.delete, object_key)
        except Exception:  # noqa: BLE001
            ARTIFACT_WRITE_ROLLBACK.labels("failed").inc()
            logger.exception(
                "uncommitted artifact object rollback failed",
                extra={"object_key": object_key},
            )
        else:
            ARTIFACT_WRITE_ROLLBACK.labels("deleted").inc()

    async def _classify_lease_loss(self, job_id: str) -> bool:
        """Return true only when a durable cancellation explains the fencing."""
        try:
            current = await self.runtime.jobs.get_by_id(job_id)
        except Exception:  # noqa: BLE001
            current = None
        if current is not None and current.status == JobStatus.canceled.value:
            GENERATION_LEASE_EVENTS.labels("canceled").inc()
            logger.info(
                "generation job cancellation fenced active worker",
                extra={"job_id": job_id},
            )
            return True
        GENERATION_LEASE_EVENTS.labels("lost").inc()
        logger.warning(
            "generation job lease lost",
            extra={"job_id": job_id},
        )
        return False

    async def _finish_lease_loss(
        self,
        job_id: str,
        lost_event: asyncio.Event,
        canceled_event: asyncio.Event,
    ) -> bool:
        if not lost_event.is_set():
            if await self._classify_lease_loss(job_id):
                canceled_event.set()
            lost_event.set()
        return canceled_event.is_set()

    async def _lease_heartbeat(
        self,
        job_id: str,
        lease_token: str,
        stop_event: asyncio.Event,
        lost_event: asyncio.Event,
        canceled_event: asyncio.Event,
    ) -> None:
        interval = self.runtime.settings.job_lease_heartbeat_seconds
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                renewed = await self.runtime.jobs.heartbeat_running(
                    job_id,
                    lease_token,
                    self.runtime.settings.job_stale_seconds,
                )
            except Exception:  # noqa: BLE001
                GENERATION_LEASE_EVENTS.labels("renewal_error").inc()
                logger.exception(
                    "generation job lease renewal failed",
                    extra={"job_id": job_id},
                )
                continue
            if not renewed:
                await self._finish_lease_loss(
                    job_id,
                    lost_event,
                    canceled_event,
                )
                return
            GENERATION_LEASE_EVENTS.labels("renewed").inc()

    @staticmethod
    def _ensure_lease(lost_event: asyncio.Event) -> None:
        if lost_event.is_set():
            raise JobLeaseLost("生成任务租约已失效")

    async def handle(self, message: JobMessage) -> bool:
        lease_token = uuid4().hex
        try:
            job, claimed = await self.runtime.jobs.claim_running(
                message.job_id,
                lease_token=lease_token,
                stale_after_seconds=self.runtime.settings.job_stale_seconds,
            )
        except RecordNotFound:
            # A durable queue can outlive a deleted/corrupted job row. Treat
            # this as a safely discardable poison message so it is not
            # reclaimed forever by every worker.
            logger.warning("discarding queue message for missing job", extra={"job_id": message.job_id})
            return True
        if not claimed:
            if job.status == JobStatus.running.value:
                # A reclaimed Redis message can belong to a live worker whose
                # database lease has not expired yet. Do not ACK it: otherwise
                # a crash of the original worker can strand the job forever.
                return False
            return True

        lease_stop = asyncio.Event()
        lease_lost = asyncio.Event()
        lease_canceled = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._lease_heartbeat(
                job.id,
                lease_token,
                lease_stop,
                lease_lost,
                lease_canceled,
            )
        )
        try:
            return await self._handle_claimed_job(
                job,
                lease_token=lease_token,
                lease_stop=lease_stop,
                lease_lost=lease_lost,
                lease_canceled=lease_canceled,
            )
        finally:
            lease_stop.set()
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)

    async def _handle_claimed_job(
        self,
        job,
        *,
        lease_token: str,
        lease_stop: asyncio.Event,
        lease_lost: asyncio.Event,
        lease_canceled: asyncio.Event,
    ) -> bool:
        object_key: str | None = None
        metadata_committed = False
        try:
            self._ensure_lease(lease_lost)
            if job.convert_pdf and not self.runtime.settings.pdf_conversion_enabled:
                raise ArtifactValidationError("PDF 转换当前未启用")
            version = await self.runtime.templates.get_version_for_job(
                job.tenant_id,
                job.template_version_id,
            )
            record = self.templates.as_record(version)
            form_data = validate_form_data(
                FormSchema.model_validate(job.form_schema_snapshot or {}),
                job.form_data or {},
                max_fields=self.runtime.settings.max_form_fields,
                max_value_bytes=self.runtime.settings.max_form_value_bytes,
            )
            original = await self._run_stage(
                "object_read",
                self.runtime.object_store.get,
                version.original_object_key,
                self.runtime.settings.max_upload_bytes,
            )
            self._ensure_lease(lease_lost)
            if (
                len(original) != version.original_size_bytes
                or hashlib.sha256(original).hexdigest() != version.original_sha256
            ):
                raise TemplateValidationError("模板原始文件校验失败")
            annotations = validate_annotations(
                record.blocks,
                [FieldAnnotation.model_validate(item) for item in (job.annotation_snapshot or [])],
            )
            image_replacements = await resolve_image_replacements(
                self.runtime,
                job.tenant_id,
                record.blocks,
                annotations,
                form_data,
            )
            self._ensure_lease(lease_lost)
            extension = "pdf" if job.convert_pdf else "docx"
            content_type = (
                "application/pdf"
                if extension == "pdf"
                else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            )
            try:
                content, _summary = await self._run_stage(
                    "document_render",
                    render_document_isolated,
                    original,
                    record.blocks,
                    annotations,
                    form_data,
                    image_replacements,
                    convert_pdf=job.convert_pdf,
                    max_artifact_bytes=self.runtime.settings.max_artifact_bytes,
                    memory_limit_bytes=self.runtime.settings.document_render_memory_bytes,
                    timeout_seconds=self.runtime.settings.document_render_timeout_seconds,
                    pdf_converter_path=str(self.runtime.settings.pdf_converter_path),
                )
            except DocumentRenderTimeout:
                DOCUMENT_RENDER_OUTCOMES.labels("timeout").inc()
                raise
            except ArtifactValidationError:
                DOCUMENT_RENDER_OUTCOMES.labels("rejected").inc()
                raise
            except Exception:
                DOCUMENT_RENDER_OUTCOMES.labels("failed").inc()
                raise
            else:
                DOCUMENT_RENDER_OUTCOMES.labels("succeeded").inc()
            self._ensure_lease(lease_lost)
            if len(content) > self.runtime.settings.max_artifact_bytes:
                raise ArtifactValidationError("生成产物超过大小限制")
            if extension == "pdf" and not content.startswith(b"%PDF"):
                raise ArtifactValidationError("PDF 产物格式校验失败")
            if extension == "docx":
                try:
                    with zipfile.ZipFile(io.BytesIO(content)) as artifact_zip:
                        names = set(artifact_zip.namelist())
                        if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                            raise ArtifactValidationError("DOCX 产物结构校验失败")
                except ArtifactValidationError:
                    raise
                except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                    raise ArtifactValidationError("DOCX 产物格式校验失败") from exc
            # Every attempt writes a unique object. A fenced stale Worker can
            # therefore roll back only its own bytes, never the winner's object.
            object_key = (
                f"tenants/{job.tenant_id}/jobs/{job.id}/attempts/"
                f"{lease_token}/artifact.{extension}"
            )
            self._ensure_lease(lease_lost)
            metadata = await self._run_stage(
                "artifact_write",
                self.runtime.object_store.put,
                object_key,
                content,
                content_type,
            )
            self._ensure_lease(lease_lost)
            expires_at = None
            if self.runtime.settings.artifact_retention_days is not None:
                expires_at = datetime.now(timezone.utc) + timedelta(
                    days=self.runtime.settings.artifact_retention_days
                )
            lease_stop.set()
            await self.runtime.jobs.mark_succeeded(
                job_id=job.id,
                tenant_id=job.tenant_id,
                object_key=object_key,
                filename=f"report-{job.id}.{extension}",
                content_type=content_type,
                sha256=metadata.sha256,
                size_bytes=metadata.size_bytes,
                lease_token=lease_token,
                expires_at=expires_at,
                audit=AuditContext(
                    request_id=job.request_id,
                    action="generation.succeeded",
                    resource_type="generation_job",
                    outcome="success",
                ),
            )
            metadata_committed = True
            GENERATION_JOBS.labels("succeeded").inc()
            return True
        except JobLeaseLost:
            await self._rollback_uncommitted_object(object_key, metadata_committed)
            canceled = await self._finish_lease_loss(
                job.id,
                lease_lost,
                lease_canceled,
            )
            if canceled:
                return True
            logger.warning(
                "fenced stale generation attempt",
                extra={"job_id": job.id},
            )
            return False
        except (FormValidationError, TemplateValidationError, ArtifactValidationError, RecordNotFound) as exc:
            await self._rollback_uncommitted_object(object_key, metadata_committed)
            lease_stop.set()
            try:
                await self.runtime.jobs.mark_failed(
                    job.id,
                    error_code=(
                        "GENERATION_OUTPUT_INVALID"
                        if isinstance(exc, ArtifactValidationError)
                        else "GENERATION_INPUT_INVALID"
                    ),
                    error_message=str(exc),
                    retryable=False,
                    lease_token=lease_token,
                    audit=AuditContext(
                        request_id=job.request_id,
                        action="generation.failed",
                        resource_type="generation_job",
                        outcome="failure",
                    ),
                )
            except JobLeaseLost:
                return await self._finish_lease_loss(
                    job.id,
                    lease_lost,
                    lease_canceled,
                )
            GENERATION_JOBS.labels("failed_final").inc()
            return True
        except Exception:  # noqa: BLE001
            await self._rollback_uncommitted_object(object_key, metadata_committed)
            retryable = job.attempts < self.runtime.settings.max_job_attempts
            lease_stop.set()
            try:
                await self.runtime.jobs.mark_failed(
                    job.id,
                    error_code="GENERATION_FAILED",
                    error_message="报告生成失败",
                    retryable=retryable,
                    lease_token=lease_token,
                    audit=AuditContext(
                        request_id=job.request_id,
                        action="generation.failed",
                        resource_type="generation_job",
                        outcome="failure",
                    ),
                )
            except JobLeaseLost:
                return await self._finish_lease_loss(
                    job.id,
                    lease_lost,
                    lease_canceled,
                )
            GENERATION_JOBS.labels("failed_retryable" if retryable else "failed_final").inc()
            logger.exception("generation worker failure", extra={"job_id": job.id})
            return True


class OutboxDispatcher:
    def __init__(self, runtime: ProductionRuntime):
        self.runtime = runtime

    async def run_once(self) -> int:
        events = await self.runtime.jobs.claim_outbox_batch(
            limit=self.runtime.settings.outbox_batch_size,
            lease_seconds=self.runtime.settings.outbox_lease_seconds,
        )
        for event in events:
            try:
                kind = event.kind
                message_id = await self.runtime.queue.enqueue(
                    event.job_id,
                    kind=JobKind(kind),
                )
            except Exception as exc:  # noqa: BLE001
                await self.runtime.jobs.mark_outbox_failed(
                    event.id,
                    f"{type(exc).__name__}: publish failed",
                )
                OUTBOX_EVENTS.labels("failed").inc()
                logger.exception("outbox publish failed", extra={"outbox_id": event.id})
            else:
                await self.runtime.jobs.mark_outbox_published(event.id, message_id)
                OUTBOX_EVENTS.labels("published").inc()
        return len(events)


async def verify_worker_schema(runtime: ProductionRuntime) -> None:
    """Keep non-development Workers off an un-migrated database."""
    if runtime.settings.environment.strip().lower() != "development":
        await verify_schema_revision(runtime.engine)


def _close_metrics_best_effort(metrics_server, context: str) -> None:
    try:
        metrics_server.close()
    except Exception:  # noqa: BLE001
        logger.exception("worker metrics server shutdown failed", extra={"context": context})


def _touch_marker(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _clear_marker(path: Path) -> None:
    path.unlink(missing_ok=True)


async def run_worker() -> None:
    from .config import get_settings

    settings = get_settings()
    _clear_marker(settings.worker_heartbeat_file)
    _clear_marker(settings.worker_readiness_file)
    PROCESS_INFO.labels("worker").set(1)
    WORKER_DEPENDENCY_READY.set(0)
    try:
        metrics_server = start_metrics_http_server(
            settings.worker_metrics_port,
            settings.worker_metrics_host,
        )
    except OSError:
        logger.exception("worker metrics server failed to start")
        raise
    try:
        if settings.pdf_conversion_enabled:
            await asyncio.to_thread(probe_pdf_converter, settings.pdf_converter_path)
    except Exception as exc:
        logger.exception("worker PDF converter preflight failed")
        _close_metrics_best_effort(metrics_server, "pdf_converter_failed")
        raise RuntimeError("PDF converter preflight failed") from exc
    try:
        runtime = ProductionRuntime.create(settings)
    except Exception:
        _close_metrics_best_effort(metrics_server, "runtime_create_failed")
        raise
    try:
        await verify_worker_schema(runtime)
    except Exception:
        try:
            await runtime.close()
        except Exception:  # noqa: BLE001
            logger.exception("worker runtime shutdown after schema failure failed")
        _close_metrics_best_effort(metrics_server, "schema_check_failed")
        raise
    processor = GenerationProcessor(runtime)
    dispatcher = OutboxDispatcher(runtime)
    cleanup_service = ArtifactCleanupService(runtime)
    dispatch_task = None
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []

    def request_stop() -> None:
        logger.info("worker shutdown requested")
        stop_event.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, request_stop)
        except (NotImplementedError, RuntimeError):
            continue
        installed_signals.append(signum)

    def touch_heartbeat() -> None:
        _touch_marker(runtime.settings.worker_heartbeat_file)

    async def dispatch_loop() -> None:
        last_cleanup = 0.0
        last_readiness_check = float("-inf")
        object_store_ready = False
        while True:
            dependencies_ready = True
            try:
                await dispatcher.run_once()
            except Exception:  # noqa: BLE001
                dependencies_ready = False
                logger.exception("outbox dispatch loop failed")
            try:
                QUEUE_DEPTH.set(await runtime.queue.depth())
            except Exception:  # noqa: BLE001
                dependencies_ready = False
                logger.exception("queue depth metrics update failed")
            try:
                QUEUE_PENDING.set(await runtime.queue.pending_count())
            except Exception:  # noqa: BLE001
                dependencies_ready = False
                logger.exception("queue pending metrics update failed")
            try:
                operational = await runtime.jobs.operational_metrics()
                GENERATION_OLDEST_ACTIVE_AGE.set(
                    operational["oldest_active_age_seconds"]
                )
                GENERATION_FAILED_FINAL.set(operational["failed_final"])
                OUTBOX_PENDING.set(operational["outbox_pending"])
            except Exception:  # noqa: BLE001
                dependencies_ready = False
                logger.exception("database operational metrics update failed")
            try:
                QUEUE_DEAD_LETTER_DEPTH.set(await runtime.queue.dead_letter_depth())
            except Exception:  # noqa: BLE001
                dependencies_ready = False
                logger.exception("dead-letter depth metrics update failed")
            now = time.monotonic()
            refresh_readiness = (
                now - last_readiness_check
                >= runtime.settings.worker_readiness_check_seconds
            )
            if refresh_readiness:
                last_readiness_check = now
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(runtime.object_store.ping),
                        timeout=runtime.settings.readiness_timeout_seconds,
                    )
                except Exception:  # noqa: BLE001
                    object_store_ready = False
                    logger.exception("object-store readiness check failed")
                else:
                    object_store_ready = True
            worker_ready = dependencies_ready and object_store_ready
            WORKER_DEPENDENCY_READY.set(1 if worker_ready else 0)
            if refresh_readiness or not dependencies_ready:
                try:
                    if worker_ready:
                        _touch_marker(runtime.settings.worker_readiness_file)
                    else:
                        _clear_marker(runtime.settings.worker_readiness_file)
                except OSError:
                    logger.exception("worker readiness marker update failed")
            if (
                (runtime.settings.artifact_cleanup_enabled or runtime.settings.image_asset_cleanup_enabled)
                and now - last_cleanup >= runtime.settings.artifact_cleanup_poll_seconds
            ):
                last_cleanup = now
                try:
                    await cleanup_service.run_once_with_lease()
                except Exception:  # noqa: BLE001
                    logger.exception("artifact cleanup loop failed")
            touch_heartbeat()
            await asyncio.sleep(runtime.settings.outbox_poll_seconds)

    try:
        worker = RedisStreamWorker(runtime.queue, processor.handle)
        dispatch_task = asyncio.create_task(dispatch_loop())
        while not stop_event.is_set():
            touch_heartbeat()
            try:
                await worker.run_once(count=10, block_ms=5000)
            except Exception:  # noqa: BLE001
                logger.exception("generation worker loop failed")
                if not stop_event.is_set():
                    await asyncio.sleep(2)
    finally:
        WORKER_DEPENDENCY_READY.set(0)
        try:
            _clear_marker(runtime.settings.worker_readiness_file)
        except OSError:
            logger.exception("worker readiness marker cleanup failed")
        for signum in installed_signals:
            loop.remove_signal_handler(signum)
        if dispatch_task is not None:
            dispatch_task.cancel()
            await asyncio.gather(dispatch_task, return_exceptions=True)
        try:
            await runtime.close()
        finally:
            _close_metrics_best_effort(metrics_server, "worker_stopped")


if __name__ == "__main__":
    asyncio.run(run_worker())
