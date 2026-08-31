from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)


@dataclass
class MetricsHttpServer:
    """Own the Prometheus HTTP server and close every resource exactly once."""

    server: Any
    thread: Any
    _closed: bool = field(default=False, init=False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        first_error: Exception | None = None
        for action in (
            self.server.shutdown,
            self.server.server_close,
            lambda: self.thread.join(timeout=5.0),
        ):
            try:
                action()
            except Exception as exc:  # noqa: BLE001
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise RuntimeError("Prometheus metrics server shutdown failed") from first_error


def start_metrics_http_server(port: int, host: str) -> MetricsHttpServer:
    server, thread = start_http_server(port, addr=host)
    return MetricsHttpServer(server=server, thread=thread)


PROCESS_INFO = Gauge(
    "reportflow_process_info",
    "ReportFlow process role heartbeat.",
    ("component",),
)
WORKER_DEPENDENCY_READY = Gauge(
    "reportflow_worker_dependency_ready",
    "Whether the Worker can currently reach its required dependencies.",
)
HTTP_REQUESTS = Counter(
    "reportflow_http_requests_total",
    "Total HTTP requests.",
    ("method", "route", "status"),
)
HTTP_LATENCY = Histogram(
    "reportflow_http_request_duration_seconds",
    "HTTP request duration.",
    ("method", "route"),
)
API_DEPENDENCY_READY = Gauge(
    "reportflow_api_dependency_ready",
    "Whether the API can currently reach each required dependency.",
    ("component",),
)
API_READINESS_CHECKS = Counter(
    "reportflow_api_readiness_checks_total",
    "Bounded API readiness checks by outcome.",
    ("outcome",),
)
API_READINESS_DURATION = Histogram(
    "reportflow_api_readiness_duration_seconds",
    "Duration of shared API dependency-readiness checks.",
)
GENERATION_JOBS = Counter(
    "reportflow_generation_jobs_total",
    "Generation jobs by terminal outcome.",
    ("outcome",),
)
GENERATION_LEASE_EVENTS = Counter(
    "reportflow_generation_lease_events_total",
    "Generation job lease renewal and fencing outcomes.",
    ("outcome",),
)
GENERATION_STAGE_SECONDS = Histogram(
    "reportflow_generation_stage_duration_seconds",
    "Generation worker stage duration.",
    ("stage",),
)
DOCUMENT_RENDER_OUTCOMES = Counter(
    "reportflow_document_render_total",
    "Isolated document render outcomes.",
    ("outcome",),
)
TEMPLATE_PARSE_SECONDS = Histogram(
    "reportflow_template_parse_duration_seconds",
    "DOCX template parse duration.",
)
TEMPLATE_PARSE_OUTCOMES = Counter(
    "reportflow_template_parse_total",
    "DOCX template parse outcomes.",
    ("outcome",),
)
LLM_REQUESTS = Counter(
    "reportflow_llm_refiner_requests_total",
    "LLM refiner outcomes.",
    ("outcome",),
)
LLM_LATENCY = Histogram(
    "reportflow_llm_refiner_duration_seconds",
    "LLM refiner request duration.",
)
RATE_LIMIT_REJECTIONS = Counter(
    "reportflow_rate_limit_rejections_total",
    "Requests rejected by the distributed rate limiter.",
    ("method", "reason"),
)
HTTP_BOUNDARY_REJECTIONS = Counter(
    "reportflow_http_boundary_rejections_total",
    "Requests rejected by bounded HTTP ingress controls.",
    ("reason",),
)
GENERATION_CAPACITY_REJECTIONS = Counter(
    "reportflow_generation_capacity_rejections_total",
    "Generation requests rejected by the active-job capacity guard.",
    ("reason",),
)
IDEMPOTENCY_DUAL_WRITE_REJECTIONS = Counter(
    "reportflow_idempotency_dual_write_rejections_total",
    "New generation requests rejected after the approved dual-write window expired.",
)
IDEMPOTENCY_DUAL_WRITE_DEADLINE = Gauge(
    "reportflow_idempotency_dual_write_deadline_seconds",
    "UTC epoch deadline for an active idempotency dual-write window; zero in digest mode.",
)
AUTHENTICATION_FAILURES = Counter(
    "reportflow_authentication_failures_total",
    "Authentication attempts rejected before tenant access.",
    ("reason",),
)
AUTHORIZATION_DENIALS = Counter(
    "reportflow_authorization_denials_total",
    "Requests denied by identity provisioning or RBAC.",
    ("reason",),
)
AUDIT_FAILURES = Counter(
    "reportflow_audit_write_failures_total",
    "Audit persistence failures.",
)
SECURITY_EVENT_FAILURES = Counter(
    "reportflow_security_event_write_failures_total",
    "Security-event persistence failures.",
)
QUEUE_DEPTH = Gauge(
    "reportflow_generation_queue_depth",
    "Current Redis generation consumer-group lag (not-yet-delivered messages).",
)
QUEUE_PENDING = Gauge(
    "reportflow_generation_queue_pending",
    "Current Redis consumer-group pending generation messages.",
)
QUEUE_DEAD_LETTER_DEPTH = Gauge(
    "reportflow_generation_dead_letter_depth",
    "Current Redis generation dead-letter stream length.",
)
GENERATION_OLDEST_ACTIVE_AGE = Gauge(
    "reportflow_generation_oldest_active_age_seconds",
    "Age since the oldest queued, running, or retryable generation job was created.",
)
GENERATION_FAILED_FINAL = Gauge(
    "reportflow_generation_failed_final",
    "Current number of generation jobs in the terminal failed state.",
)
OUTBOX_PENDING = Gauge(
    "reportflow_outbox_pending",
    "Current number of unpublished or leased outbox events.",
)


QUEUE_DEAD_LETTERS = Counter(
    "reportflow_generation_dead_letter_total",
    "Generation messages moved to or rejected by the dead-letter stream.",
    ("reason", "outcome"),
)


ARTIFACT_CLEANUP = Counter(
    "reportflow_artifact_cleanup_total",
    "Artifact retention cleanup outcomes.",
    ("outcome",),
)


IMAGE_ASSET_CLEANUP = Counter(
    "reportflow_image_asset_cleanup_total",
    "Uploaded image retention cleanup outcomes.",
    ("outcome",),
)


ARTIFACT_WRITE_ROLLBACK = Counter(
    "reportflow_artifact_write_rollback_total",
    "Rollback outcomes for object writes without committed metadata.",
    ("outcome",),
)
ARTIFACT_DOWNLOADS = Counter(
    "reportflow_artifact_downloads_total",
    "Artifact download outcomes.",
    ("outcome",),
)
ARTIFACT_DOWNLOAD_ACTIVE = Gauge(
    "reportflow_artifact_download_active",
    "Artifact downloads currently holding a spool slot.",
)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST


OUTBOX_EVENTS = Counter(
    "reportflow_outbox_events_total",
    "Durable outbox publish outcomes.",
    ("outcome",),
)
