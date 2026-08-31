from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .identity_validation import validate_request_id


class DatabaseMigrationSettings(BaseSettings):
    """Minimal Alembic configuration isolated from application secrets."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    environment: str = Field("development", validation_alias="REPORTFLOW_ENVIRONMENT")
    database_url: str = Field(
        "postgresql+asyncpg://reportflow:reportflow@127.0.0.1:5432/reportflow",
        validation_alias="REPORTFLOW_DATABASE_URL",
    )
    database_connect_timeout_seconds: float = Field(
        10.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_DATABASE_CONNECT_TIMEOUT_SECONDS",
    )
    database_migration_statement_timeout_ms: int = Field(
        300_000,
        ge=10_000,
        le=3_600_000,
        validation_alias="REPORTFLOW_DATABASE_MIGRATION_STATEMENT_TIMEOUT_MS",
    )
    database_migration_lock_timeout_ms: int = Field(
        10_000,
        ge=100,
        le=300_000,
        validation_alias="REPORTFLOW_DATABASE_MIGRATION_LOCK_TIMEOUT_MS",
    )
    database_idle_transaction_timeout_ms: int = Field(
        30_000,
        ge=1_000,
        le=600_000,
        validation_alias="REPORTFLOW_DATABASE_IDLE_TRANSACTION_TIMEOUT_MS",
    )
    database_runtime_role: str = Field(
        "reportflow_runtime",
        validation_alias="REPORTFLOW_DATABASE_RUNTIME_ROLE",
    )
    database_identity_provisioner_role: str = Field(
        "reportflow_provisioner",
        validation_alias="REPORTFLOW_DATABASE_IDENTITY_PROVISIONER_ROLE",
    )
    database_backup_role: str = Field(
        "reportflow_backup",
        validation_alias="REPORTFLOW_DATABASE_BACKUP_ROLE",
    )

    @model_validator(mode="after")
    def validate_migration_boundary(self) -> "DatabaseMigrationSettings":
        environment = self.environment.strip().lower()
        if environment not in {"development", "staging", "production"}:
            raise ValueError(
                "REPORTFLOW_ENVIRONMENT 必须是 development、staging 或 production"
            )
        if (
            self.database_migration_lock_timeout_ms
            > self.database_migration_statement_timeout_ms
        ):
            raise ValueError("数据库 migration lock timeout 不能高于 statement timeout")
        roles = (
            self.database_runtime_role,
            self.database_identity_provisioner_role,
            self.database_backup_role,
        )
        if len(set(roles)) != len(roles) or any(
            re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None
            for role in roles
        ):
            raise ValueError("数据库目标角色名必须安全且彼此不同")
        if environment == "production":
            endpoint = urlparse(self.database_url)
            if endpoint.scheme != "postgresql+asyncpg" or not endpoint.hostname:
                raise ValueError("production 迁移必须使用 PostgreSQL（asyncpg）")
            query = parse_qs(endpoint.query, keep_blank_values=True)
            if query.get("ssl") != ["verify-full"]:
                raise ValueError(
                    "production 迁移数据库必须配置 ssl=verify-full 并校验证书与主机名"
                )
        return self


class Settings(BaseSettings):
    """Typed runtime configuration; secrets are injected, never stored in code."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    environment: str = Field("development", validation_alias="REPORTFLOW_ENVIRONMENT")
    log_level: str = Field("INFO", validation_alias="REPORTFLOW_LOG_LEVEL")
    log_json: bool = Field(True, validation_alias="REPORTFLOW_LOG_JSON")
    api_allowed_hosts: str = Field(
        "test,localhost,127.0.0.1,reportflow-api",
        validation_alias="REPORTFLOW_API_ALLOWED_HOSTS",
    )
    api_limit_concurrency: int = Field(
        200,
        ge=10,
        le=10_000,
        validation_alias="REPORTFLOW_API_LIMIT_CONCURRENCY",
    )
    api_backlog: int = Field(
        2048,
        ge=64,
        le=65_535,
        validation_alias="REPORTFLOW_API_BACKLOG",
    )
    api_timeout_keep_alive_seconds: int = Field(
        5,
        ge=1,
        le=75,
        validation_alias="REPORTFLOW_API_TIMEOUT_KEEP_ALIVE_SECONDS",
    )
    api_graceful_shutdown_seconds: int = Field(
        25,
        ge=5,
        le=300,
        validation_alias="REPORTFLOW_API_GRACEFUL_SHUTDOWN_SECONDS",
    )
    readiness_timeout_seconds: float = Field(
        2.5,
        ge=0.5,
        le=30.0,
        validation_alias="REPORTFLOW_READINESS_TIMEOUT_SECONDS",
    )
    api_h11_max_incomplete_event_bytes: int = Field(
        32 * 1024,
        ge=8 * 1024,
        le=1024 * 1024,
        validation_alias="REPORTFLOW_API_H11_MAX_INCOMPLETE_EVENT_BYTES",
    )
    data_dir: Path = Field(Path(".reportflow-data"), validation_alias="REPORTFLOW_DATA_DIR")
    max_upload_bytes: int = Field(
        50 * 1024 * 1024,
        ge=1024,
        le=500 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_UPLOAD_BYTES",
    )
    max_image_asset_bytes: int = Field(
        10 * 1024 * 1024,
        ge=1024,
        le=100 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_IMAGE_ASSET_BYTES",
    )
    max_generation_image_bytes_per_job: int = Field(
        100 * 1024 * 1024,
        ge=1024,
        le=2 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_GENERATION_IMAGE_BYTES_PER_JOB",
    )

    max_docx_members: int = Field(
        2000,
        ge=10,
        le=10000,
        validation_alias="REPORTFLOW_MAX_DOCX_MEMBERS",
    )
    max_docx_uncompressed_bytes: int = Field(
        250 * 1024 * 1024,
        ge=1024 * 1024,
        le=2 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_DOCX_UNCOMPRESSED_BYTES",
    )
    max_docx_compression_ratio: float = Field(
        1000.0,
        ge=1.0,
        le=1_000_000.0,
        validation_alias="REPORTFLOW_MAX_DOCX_COMPRESSION_RATIO",
    )
    docx_parse_memory_bytes: int = Field(
        512 * 1024 * 1024,
        ge=64 * 1024 * 1024,
        le=4 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_DOCX_PARSE_MEMORY_BYTES",
    )
    template_parse_timeout_seconds: float = Field(
        30.0,
        ge=1.0,
        le=300.0,
        validation_alias="REPORTFLOW_TEMPLATE_PARSE_TIMEOUT_SECONDS",
    )
    document_render_memory_bytes: int = Field(
        1024 * 1024 * 1024,
        ge=256 * 1024 * 1024,
        le=4 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_DOCUMENT_RENDER_MEMORY_BYTES",
    )
    document_render_timeout_seconds: float = Field(
        120.0,
        ge=5.0,
        le=600.0,
        validation_alias="REPORTFLOW_DOCUMENT_RENDER_TIMEOUT_SECONDS",
    )
    pdf_conversion_enabled: bool = Field(
        False,
        validation_alias="REPORTFLOW_PDF_CONVERSION_ENABLED",
    )
    pdf_converter_path: Path = Field(
        Path("/usr/bin/soffice"),
        validation_alias="REPORTFLOW_PDF_CONVERTER_PATH",
    )
    max_artifact_bytes: int = Field(
        250 * 1024 * 1024,
        ge=1024 * 1024,
        le=2 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_ARTIFACT_BYTES",
    )
    artifact_download_temp_dir: Path = Field(
        Path("/tmp/reportflow-downloads"),
        validation_alias="REPORTFLOW_ARTIFACT_DOWNLOAD_TEMP_DIR",
    )
    max_concurrent_artifact_downloads: int = Field(
        2,
        ge=1,
        le=100,
        validation_alias="REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS",
    )
    artifact_download_acquire_timeout_seconds: float = Field(
        5.0,
        ge=0.1,
        le=300.0,
        validation_alias="REPORTFLOW_ARTIFACT_DOWNLOAD_ACQUIRE_TIMEOUT_SECONDS",
    )
    artifact_download_retry_after_seconds: int = Field(
        10,
        ge=1,
        le=3600,
        validation_alias="REPORTFLOW_ARTIFACT_DOWNLOAD_RETRY_AFTER_SECONDS",
    )
    artifact_download_spool_budget_bytes: int = Field(
        1024 * 1024 * 1024,
        ge=64 * 1024 * 1024,
        le=16 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES",
    )
    api_temp_spool_budget_bytes: int = Field(
        1024 * 1024 * 1024,
        ge=128 * 1024 * 1024,
        le=32 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_API_TEMP_SPOOL_BUDGET_BYTES",
    )
    max_json_body_bytes: int = Field(
        2 * 1024 * 1024,
        ge=1024,
        le=50 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_JSON_BODY_BYTES",
    )
    max_multipart_overhead_bytes: int = Field(
        1024 * 1024,
        ge=64 * 1024,
        le=10 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_MULTIPART_OVERHEAD_BYTES",
    )
    max_multipart_form_field_bytes: int = Field(
        64 * 1024,
        ge=1024,
        le=1024 * 1024,
        validation_alias="REPORTFLOW_MAX_MULTIPART_FORM_FIELD_BYTES",
    )
    request_body_timeout_seconds: float = Field(
        60.0,
        ge=1.0,
        le=600.0,
        validation_alias="REPORTFLOW_REQUEST_BODY_TIMEOUT_SECONDS",
    )
    max_auth_header_bytes: int = Field(
        16 * 1024,
        ge=1024,
        le=64 * 1024,
        validation_alias="REPORTFLOW_MAX_AUTH_HEADER_BYTES",
    )
    max_form_fields: int = Field(
        500,
        ge=1,
        le=5000,
        validation_alias="REPORTFLOW_MAX_FORM_FIELDS",
    )
    max_form_value_bytes: int = Field(
        100_000,
        ge=1_024,
        le=10 * 1024 * 1024,
        validation_alias="REPORTFLOW_MAX_FORM_VALUE_BYTES",
    )
    max_concurrent_template_uploads: int = Field(
        4,
        ge=1,
        le=100,
        validation_alias="REPORTFLOW_MAX_CONCURRENT_TEMPLATE_UPLOADS",
    )
    upload_acquire_timeout_seconds: float = Field(
        1.0,
        ge=0.1,
        le=60.0,
        validation_alias="REPORTFLOW_UPLOAD_ACQUIRE_TIMEOUT_SECONDS",
    )
    upload_retry_after_seconds: int = Field(
        5,
        ge=1,
        le=3600,
        validation_alias="REPORTFLOW_UPLOAD_RETRY_AFTER_SECONDS",
    )
    upload_spool_memory_threshold_bytes: int = Field(
        1024 * 1024,
        ge=64 * 1024,
        le=16 * 1024 * 1024,
        validation_alias="REPORTFLOW_UPLOAD_SPOOL_MEMORY_THRESHOLD_BYTES",
    )
    upload_spool_budget_bytes: int = Field(
        512 * 1024 * 1024,
        ge=64 * 1024 * 1024,
        le=16 * 1024 * 1024 * 1024,
        validation_alias="REPORTFLOW_UPLOAD_SPOOL_BUDGET_BYTES",
    )
    max_active_generation_jobs_per_tenant: int = Field(
        100,
        ge=1,
        le=100_000,
        validation_alias="REPORTFLOW_MAX_ACTIVE_GENERATION_JOBS_PER_TENANT",
    )
    max_active_generation_jobs_global: int = Field(
        5_000,
        ge=1,
        le=1_000_000,
        validation_alias="REPORTFLOW_MAX_ACTIVE_GENERATION_JOBS_GLOBAL",
    )
    generation_capacity_retry_after_seconds: int = Field(
        30,
        ge=1,
        le=3600,
        validation_alias="REPORTFLOW_GENERATION_CAPACITY_RETRY_AFTER_SECONDS",
    )
    idempotency_key_storage_mode: str = Field(
        "digest",
        validation_alias="REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE",
    )
    idempotency_dual_write_approved: bool = Field(
        False,
        validation_alias="REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED",
    )
    idempotency_dual_write_approval_id: str | None = Field(
        None,
        validation_alias="REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID",
    )
    idempotency_dual_write_expires_at: datetime | None = Field(
        None,
        validation_alias="REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT",
    )
    database_url: str = Field(
        "postgresql+asyncpg://reportflow:reportflow@127.0.0.1:5432/reportflow",
        validation_alias="REPORTFLOW_DATABASE_URL",
    )
    database_pool_size: int = Field(
        10,
        ge=1,
        le=100,
        validation_alias="REPORTFLOW_DATABASE_POOL_SIZE",
    )
    database_max_overflow: int = Field(
        20,
        ge=0,
        le=200,
        validation_alias="REPORTFLOW_DATABASE_MAX_OVERFLOW",
    )
    database_pool_timeout_seconds: int = Field(
        30,
        ge=1,
        le=300,
        validation_alias="REPORTFLOW_DATABASE_POOL_TIMEOUT_SECONDS",
    )
    database_pool_recycle_seconds: int = Field(
        1800,
        ge=60,
        le=86400,
        validation_alias="REPORTFLOW_DATABASE_POOL_RECYCLE_SECONDS",
    )
    database_connect_timeout_seconds: float = Field(
        10.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_DATABASE_CONNECT_TIMEOUT_SECONDS",
    )
    database_statement_timeout_ms: int = Field(
        30_000,
        ge=1_000,
        le=600_000,
        validation_alias="REPORTFLOW_DATABASE_STATEMENT_TIMEOUT_MS",
    )
    database_lock_timeout_ms: int = Field(
        5_000,
        ge=100,
        le=120_000,
        validation_alias="REPORTFLOW_DATABASE_LOCK_TIMEOUT_MS",
    )
    database_idle_transaction_timeout_ms: int = Field(
        30_000,
        ge=1_000,
        le=600_000,
        validation_alias="REPORTFLOW_DATABASE_IDLE_TRANSACTION_TIMEOUT_MS",
    )
    database_migration_statement_timeout_ms: int = Field(
        300_000,
        ge=10_000,
        le=3_600_000,
        validation_alias="REPORTFLOW_DATABASE_MIGRATION_STATEMENT_TIMEOUT_MS",
    )
    database_migration_lock_timeout_ms: int = Field(
        10_000,
        ge=100,
        le=300_000,
        validation_alias="REPORTFLOW_DATABASE_MIGRATION_LOCK_TIMEOUT_MS",
    )
    redis_url: str = Field(
        "redis://127.0.0.1:6379/0",
        validation_alias="REPORTFLOW_REDIS_URL",
    )
    redis_socket_timeout_seconds: float = Field(
        5.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_REDIS_SOCKET_TIMEOUT_SECONDS",
    )
    redis_socket_connect_timeout_seconds: float = Field(
        5.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS",
    )
    rate_limit_enabled: bool = Field(True, validation_alias="REPORTFLOW_RATE_LIMIT_ENABLED")
    rate_limit_requests: int = Field(120, ge=1, le=100_000, validation_alias="REPORTFLOW_RATE_LIMIT_REQUESTS")
    rate_limit_source_requests: int = Field(
        1200,
        ge=1,
        le=1_000_000,
        validation_alias="REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS",
    )
    rate_limit_window_seconds: int = Field(60, ge=1, le=3600, validation_alias="REPORTFLOW_RATE_LIMIT_WINDOW_SECONDS")
    queue_stream: str = Field(
        "reportflow:generation",
        validation_alias="REPORTFLOW_QUEUE_STREAM",
    )
    queue_group: str = Field(
        "reportflow-workers",
        validation_alias="REPORTFLOW_QUEUE_GROUP",
    )
    queue_dead_letter_stream: str = Field(
        "reportflow:generation:dead-letter",
        validation_alias="REPORTFLOW_QUEUE_DEAD_LETTER_STREAM",
    )
    queue_dead_letter_maxlen: int = Field(
        10_000,
        ge=100,
        le=1_000_000,
        validation_alias="REPORTFLOW_QUEUE_DEAD_LETTER_MAXLEN",
    )
    queue_max_delivery_attempts: int = Field(
        5,
        ge=2,
        le=100,
        validation_alias="REPORTFLOW_QUEUE_MAX_DELIVERY_ATTEMPTS",
    )
    queue_consumer: str = Field(
        default_factory=lambda: f"worker-{uuid4().hex[:12]}",
        validation_alias="REPORTFLOW_QUEUE_CONSUMER",
    )

    max_job_attempts: int = Field(
        3,
        ge=1,
        le=20,
        validation_alias="REPORTFLOW_MAX_JOB_ATTEMPTS",
    )
    job_stale_seconds: int = Field(
        300,
        ge=60,
        le=86400,
        validation_alias="REPORTFLOW_JOB_STALE_SECONDS",
    )
    job_lease_heartbeat_seconds: float = Field(
        30.0,
        ge=1.0,
        le=300.0,
        validation_alias="REPORTFLOW_JOB_LEASE_HEARTBEAT_SECONDS",
    )
    outbox_batch_size: int = Field(
        50,
        ge=1,
        le=500,
        validation_alias="REPORTFLOW_OUTBOX_BATCH_SIZE",
    )
    outbox_lease_seconds: int = Field(
        60,
        ge=10,
        le=3600,
        validation_alias="REPORTFLOW_OUTBOX_LEASE_SECONDS",
    )
    outbox_poll_seconds: float = Field(
        1.0,
        ge=0.1,
        le=60.0,
        validation_alias="REPORTFLOW_OUTBOX_POLL_SECONDS",
    )
    artifact_retention_days: int | None = Field(
        None,
        ge=1,
        le=3650,
        validation_alias="REPORTFLOW_ARTIFACT_RETENTION_DAYS",
    )
    image_asset_retention_hours: int | None = Field(
        None,
        ge=1,
        le=8760,
        validation_alias="REPORTFLOW_IMAGE_ASSET_RETENTION_HOURS",
    )
    image_asset_cleanup_enabled: bool = Field(
        False,
        validation_alias="REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED",
    )
    image_asset_cleanup_approved: bool = Field(
        False,
        validation_alias="REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED",
    )
    artifact_cleanup_enabled: bool = Field(
        False,
        validation_alias="REPORTFLOW_ARTIFACT_CLEANUP_ENABLED",
    )
    artifact_cleanup_batch_size: int = Field(
        100,
        ge=1,
        le=1000,
        validation_alias="REPORTFLOW_ARTIFACT_CLEANUP_BATCH_SIZE",
    )
    artifact_cleanup_lease_seconds: int = Field(
        300,
        ge=30,
        le=3600,
        validation_alias="REPORTFLOW_ARTIFACT_CLEANUP_LEASE_SECONDS",
    )
    artifact_cleanup_poll_seconds: float = Field(
        60.0,
        ge=10.0,
        le=3600.0,
        validation_alias="REPORTFLOW_ARTIFACT_CLEANUP_POLL_SECONDS",
    )
    worker_heartbeat_file: Path = Field(
        Path("/tmp/reportflow-worker-heartbeat"),
        validation_alias="REPORTFLOW_WORKER_HEARTBEAT_FILE",
    )
    worker_readiness_file: Path = Field(
        Path("/tmp/reportflow-worker-ready"),
        validation_alias="REPORTFLOW_WORKER_READINESS_FILE",
    )
    worker_readiness_check_seconds: float = Field(
        10.0,
        ge=0.1,
        le=300.0,
        validation_alias="REPORTFLOW_WORKER_READINESS_CHECK_SECONDS",
    )
    api_metrics_enabled: bool = Field(True, validation_alias="REPORTFLOW_API_METRICS_ENABLED")
    api_metrics_host: str = Field("0.0.0.0", validation_alias="REPORTFLOW_API_METRICS_HOST")
    api_metrics_port: int = Field(9091, ge=1024, le=65535, validation_alias="REPORTFLOW_API_METRICS_PORT")
    worker_metrics_host: str = Field("0.0.0.0", validation_alias="REPORTFLOW_WORKER_METRICS_HOST")
    worker_metrics_port: int = Field(9090, ge=1024, le=65535, validation_alias="REPORTFLOW_WORKER_METRICS_PORT")

    s3_endpoint_url: str | None = Field(
        None,
        validation_alias="REPORTFLOW_S3_ENDPOINT_URL",
    )
    s3_bucket: str = Field("reportflow", validation_alias="REPORTFLOW_S3_BUCKET")
    s3_region: str = Field("us-east-1", validation_alias="REPORTFLOW_S3_REGION")
    s3_access_key_id: str | None = Field(
        None,
        validation_alias="REPORTFLOW_S3_ACCESS_KEY_ID",
    )
    s3_secret_access_key: SecretStr | None = Field(
        None,
        validation_alias="REPORTFLOW_S3_SECRET_ACCESS_KEY",
    )
    s3_force_path_style: bool = Field(
        True,
        validation_alias="REPORTFLOW_S3_FORCE_PATH_STYLE",
    )
    s3_connect_timeout_seconds: float = Field(
        5.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_S3_CONNECT_TIMEOUT_SECONDS",
    )
    s3_read_timeout_seconds: float = Field(
        60.0,
        ge=0.1,
        le=600.0,
        validation_alias="REPORTFLOW_S3_READ_TIMEOUT_SECONDS",
    )
    s3_healthcheck_timeout_seconds: float = Field(
        1.0,
        ge=0.1,
        le=10.0,
        validation_alias="REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS",
    )
    s3_max_attempts: int = Field(
        3,
        ge=1,
        le=10,
        validation_alias="REPORTFLOW_S3_MAX_ATTEMPTS",
    )
    s3_server_side_encryption: str | None = Field(
        None,
        validation_alias="REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION",
    )
    s3_kms_key_id: SecretStr | None = Field(
        None,
        validation_alias="REPORTFLOW_S3_KMS_KEY_ID",
    )
    s3_bucket_key_enabled: bool = Field(
        False,
        validation_alias="REPORTFLOW_S3_BUCKET_KEY_ENABLED",
    )
    s3_require_versioning: bool = Field(
        False,
        validation_alias="REPORTFLOW_S3_REQUIRE_VERSIONING",
    )

    deepseek_api_key: SecretStr | None = Field(
        None,
        validation_alias="DEEPSEEK_API_KEY",
    )
    deepseek_base_url: str = Field(
        "https://api.deepseek.com",
        validation_alias="DEEPSEEK_BASE_URL",
    )
    deepseek_model: str = Field(
        "deepseek-chat",
        validation_alias="DEEPSEEK_MODEL",
    )
    deepseek_timeout_seconds: float = Field(
        20.0,
        ge=1.0,
        le=120.0,
        validation_alias="DEEPSEEK_TIMEOUT",
    )
    deepseek_send_document_text: bool = Field(
        False,
        validation_alias="DEEPSEEK_SEND_DOCUMENT_TEXT",
    )
    deepseek_trust_env_proxy: bool = Field(
        False,
        validation_alias="DEEPSEEK_TRUST_ENV_PROXY",
    )
    deepseek_max_prompt_bytes: int = Field(
        1 * 1024 * 1024,
        ge=1024,
        le=10 * 1024 * 1024,
        validation_alias="DEEPSEEK_MAX_PROMPT_BYTES",
    )
    deepseek_max_response_bytes: int = Field(
        1 * 1024 * 1024,
        ge=1024,
        le=10 * 1024 * 1024,
        validation_alias="DEEPSEEK_MAX_RESPONSE_BYTES",
    )
    deepseek_max_concurrent_requests: int = Field(
        4,
        ge=1,
        le=32,
        validation_alias="DEEPSEEK_MAX_CONCURRENT_REQUESTS",
    )
    deepseek_acquire_timeout_seconds: float = Field(
        0.5,
        ge=0.01,
        le=10.0,
        validation_alias="DEEPSEEK_ACQUIRE_TIMEOUT_SECONDS",
    )
    deepseek_circuit_failure_threshold: int = Field(
        3,
        ge=1,
        le=20,
        validation_alias="DEEPSEEK_CIRCUIT_FAILURE_THRESHOLD",
    )
    deepseek_circuit_open_seconds: float = Field(
        60.0,
        ge=1.0,
        le=600.0,
        validation_alias="DEEPSEEK_CIRCUIT_OPEN_SECONDS",
    )
    document_agent_enabled: bool = Field(
        False,
        validation_alias="REPORTFLOW_DOCUMENT_AGENT_ENABLED",
    )
    document_agent_max_steps: int = Field(
        8,
        ge=1,
        le=32,
        validation_alias="REPORTFLOW_DOCUMENT_AGENT_MAX_STEPS",
    )
    document_agent_max_run_seconds: float = Field(
        60.0,
        ge=1.0,
        le=600.0,
        validation_alias="REPORTFLOW_DOCUMENT_AGENT_MAX_RUN_SECONDS",
    )
    document_agent_max_tool_calls: int = Field(
        6,
        ge=1,
        le=32,
        validation_alias="REPORTFLOW_DOCUMENT_AGENT_MAX_TOOL_CALLS",
    )
    document_agent_max_search_results: int = Field(
        8,
        ge=1,
        le=25,
        validation_alias="REPORTFLOW_DOCUMENT_AGENT_MAX_SEARCH_RESULTS",
    )

    oidc_issuer: str | None = Field(None, validation_alias="REPORTFLOW_OIDC_ISSUER")
    oidc_audience: str | None = Field(None, validation_alias="REPORTFLOW_OIDC_AUDIENCE")
    oidc_jwks_url: str | None = Field(None, validation_alias="REPORTFLOW_OIDC_JWKS_URL")
    oidc_timeout_seconds: float = Field(
        10.0,
        ge=0.1,
        le=120.0,
        validation_alias="REPORTFLOW_OIDC_TIMEOUT_SECONDS",
    )
    oidc_jwks_cache_seconds: float = Field(
        300.0,
        ge=30.0,
        le=3600.0,
        validation_alias="REPORTFLOW_OIDC_JWKS_CACHE_SECONDS",
    )
    oidc_jwks_min_refresh_interval_seconds: float = Field(
        30.0,
        ge=1.0,
        le=300.0,
        validation_alias="REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS",
    )
    oidc_jwks_lock_timeout_seconds: float = Field(
        2.0,
        ge=0.1,
        le=10.0,
        validation_alias="REPORTFLOW_OIDC_JWKS_LOCK_TIMEOUT_SECONDS",
    )
    oidc_leeway_seconds: float = Field(
        30.0,
        ge=0.0,
        le=300.0,
        validation_alias="REPORTFLOW_OIDC_LEEWAY_SECONDS",
    )
    identity_auto_provision: bool = Field(False, validation_alias="REPORTFLOW_IDENTITY_AUTO_PROVISION")
    dev_auth_enabled: bool = Field(False, validation_alias="REPORTFLOW_DEV_AUTH_ENABLED")
    docs_enabled: bool = Field(False, validation_alias="REPORTFLOW_DOCS_ENABLED")

    def allowed_hostnames(self) -> tuple[str, ...]:
        hosts = tuple(
            item.strip().lower().rstrip(".")
            for item in self.api_allowed_hosts.split(",")
            if item.strip()
        )
        if not hosts:
            raise ValueError("API Host 白名单不能为空")
        if len(set(hosts)) != len(hosts):
            raise ValueError("API Host 白名单不能包含重复项")
        for host in hosts:
            if (
                host == "*"
                or len(host) > 253
                or ".." in host
                or any(character.isspace() for character in host)
                or any(character in host for character in "/\\:@")
            ):
                raise ValueError("API Host 白名单只允许不带端口的精确主机名")
            labels = host.split(".")
            if any(
                not label
                or len(label) > 63
                or not label[0].isalnum()
                or not label[-1].isalnum()
                or any(not (character.isalnum() or character == "-") for character in label)
                for label in labels
            ):
                raise ValueError("API Host 白名单包含非法主机名")
        return hosts

    @model_validator(mode="after")
    def validate_environment_boundaries(self) -> "Settings":
        environment = self.environment.strip().lower()
        self.allowed_hostnames()
        if self.artifact_cleanup_enabled != (self.artifact_retention_days is not None):
            raise ValueError(
                "产物清理必须同时配置 REPORTFLOW_ARTIFACT_RETENTION_DAYS 和 REPORTFLOW_ARTIFACT_CLEANUP_ENABLED"
            )
        if self.image_asset_cleanup_enabled != (self.image_asset_retention_hours is not None):
            raise ValueError(
                "图片资产清理必须同时配置 REPORTFLOW_IMAGE_ASSET_RETENTION_HOURS 和 REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED"
            )
        if self.artifact_cleanup_enabled or self.image_asset_cleanup_enabled:
            bounded_delete_seconds = (
                self.s3_connect_timeout_seconds + self.s3_read_timeout_seconds
            ) * self.s3_max_attempts
            if self.artifact_cleanup_lease_seconds <= bounded_delete_seconds + 5:
                raise ValueError(
                    "清理 lease 必须大于 S3 单次删除最坏超时并预留 fencing 余量"
                )
        if self.image_asset_cleanup_enabled and not self.image_asset_cleanup_approved:
            raise ValueError(
                "图片资产自动物理清理必须显式设置 REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED=true"
            )
        if self.image_asset_cleanup_approved and not self.image_asset_cleanup_enabled:
            raise ValueError("图片资产清理审批标记不能在清理关闭时单独启用")
        if self.max_generation_image_bytes_per_job < self.max_image_asset_bytes:
            raise ValueError("单任务图片总预算不能低于单图片上限")
        if self.pdf_conversion_enabled and not self.pdf_converter_path.is_absolute():
            raise ValueError("启用 PDF 转换时，转换器路径必须是绝对路径")
        encryption = (self.s3_server_side_encryption or "").strip()
        if encryption and encryption not in {"AES256", "aws:kms"}:
            raise ValueError("S3 服务端加密只支持 AES256 或 aws:kms")
        kms_key_id = (
            self.s3_kms_key_id.get_secret_value().strip()
            if self.s3_kms_key_id is not None
            else ""
        )
        if encryption == "aws:kms" and not kms_key_id:
            raise ValueError("S3 aws:kms 加密必须配置 KMS key ID")
        if encryption != "aws:kms" and (kms_key_id or self.s3_bucket_key_enabled):
            raise ValueError("KMS key ID 和 bucket key 只能用于 S3 aws:kms 加密")
        if not self.queue_dead_letter_stream or self.queue_dead_letter_stream == self.queue_stream:
            raise ValueError("死信流必须存在且不能与任务流相同")
        if self.worker_heartbeat_file == self.worker_readiness_file:
            raise ValueError("Worker liveness 和 readiness 标记文件不能相同")
        if self.rate_limit_source_requests < self.rate_limit_requests:
            raise ValueError("source 限流上限不能低于 credential 限流上限")
        if self.database_lock_timeout_ms > self.database_statement_timeout_ms:
            raise ValueError("数据库 lock timeout 不能高于 statement timeout")
        if (
            self.s3_healthcheck_timeout_seconds * 2
            >= self.readiness_timeout_seconds
        ):
            raise ValueError(
                "S3 健康检查最坏连接与读取时间必须低于 readiness 总超时"
            )
        if self.job_lease_heartbeat_seconds * 3 > self.job_stale_seconds:
            raise ValueError("任务租约必须至少覆盖三次 heartbeat 间隔")
        if (
            self.oidc_jwks_min_refresh_interval_seconds
            > self.oidc_jwks_cache_seconds
        ):
            raise ValueError("OIDC JWKS 最小刷新间隔不能超过缓存 TTL")
        if self.oidc_jwks_lock_timeout_seconds > self.oidc_timeout_seconds:
            raise ValueError("OIDC JWKS 锁等待上限不能超过网络超时")
        if self.deepseek_acquire_timeout_seconds > self.deepseek_timeout_seconds:
            raise ValueError("DeepSeek bulkhead 等待上限不能超过请求超时")
        if (
            self.max_artifact_bytes * self.max_concurrent_artifact_downloads
            > self.artifact_download_spool_budget_bytes
        ):
            raise ValueError("并发下载上限超过临时落盘预算")
        max_upload_request_bytes = (
            self.max_upload_bytes + self.max_multipart_overhead_bytes
        )
        upload_spool_peak = (
            2 * max_upload_request_bytes * self.max_concurrent_template_uploads
        )
        if upload_spool_peak > self.upload_spool_budget_bytes:
            raise ValueError("并发上传双份 spool 峰值超过临时落盘预算")
        download_spool_peak = (
            self.max_artifact_bytes * self.max_concurrent_artifact_downloads
        )
        if (
            upload_spool_peak + download_spool_peak
            > self.api_temp_spool_budget_bytes
        ):
            raise ValueError("上传与下载并发峰值超过 API 共享临时存储预算")
        if self.log_level.strip().upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("REPORTFLOW_LOG_LEVEL 无效")
        idempotency_mode = self.idempotency_key_storage_mode.strip().lower()
        if idempotency_mode not in {"digest", "dual"}:
            raise ValueError("REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE 必须是 digest 或 dual")
        approval_id = self.idempotency_dual_write_approval_id
        expires_at = self.idempotency_dual_write_expires_at
        if idempotency_mode == "dual":
            if not self.idempotency_dual_write_approved:
                raise ValueError("幂等键双写迁移窗口必须有显式审批")
            if approval_id is None:
                raise ValueError("幂等键双写迁移窗口必须绑定审批单 ID")
            validate_request_id(approval_id)
            if (
                expires_at is None
                or expires_at.tzinfo is None
                or expires_at.utcoffset() is None
            ):
                raise ValueError("幂等键双写迁移窗口必须配置带时区截止时间")
            remaining = (
                expires_at.astimezone(timezone.utc) - datetime.now(timezone.utc)
            )
            if remaining <= timedelta(minutes=5):
                raise ValueError("幂等键双写迁移窗口截止时间必须至少晚于当前时间 5 分钟")
            if remaining > timedelta(hours=24):
                raise ValueError("幂等键双写迁移窗口最长为 24 小时")
        elif (
            self.idempotency_dual_write_approved
            or approval_id is not None
            or expires_at is not None
        ):
            raise ValueError("幂等键双写审批字段只能用于 dual 模式")
        if environment not in {"development", "staging", "production"}:
            raise ValueError("REPORTFLOW_ENVIRONMENT 必须是 development、staging 或 production")
        if environment == "production":
            if not self.artifact_download_temp_dir.is_absolute():
                raise ValueError("production 下载临时目录必须是绝对路径")
            if self.dev_auth_enabled:
                raise ValueError("production 环境禁止启用开发认证")
            if self.docs_enabled:
                raise ValueError("production 环境禁止公开 OpenAPI 文档")
            if self.identity_auto_provision:
                raise ValueError("production 环境禁止自动创建租户和成员")
            if not self.rate_limit_enabled:
                raise ValueError("production 环境必须启用限流")
            if not self.api_metrics_enabled:
                raise ValueError("production 环境必须启用独立 API 指标端口")
            if not self.log_json:
                raise ValueError("production 环境必须启用 JSON 结构化日志")
            database_endpoint = urlparse(self.database_url)
            if (
                database_endpoint.scheme != "postgresql+asyncpg"
                or not database_endpoint.hostname
            ):
                raise ValueError("production 环境必须使用 PostgreSQL（asyncpg）")
            if not (self.s3_endpoint_url or self.s3_access_key_id):
                raise ValueError("production 环境必须配置 S3/MinIO 对象存储")
            if not (self.oidc_issuer and self.oidc_audience and self.oidc_jwks_url):
                raise ValueError("production 环境必须完整配置 OIDC")
            for endpoint_name, endpoint in (("OIDC issuer", self.oidc_issuer), ("OIDC JWKS", self.oidc_jwks_url)):
                parsed = urlparse(endpoint or "")
                if parsed.scheme != "https" or not parsed.netloc:
                    raise ValueError(f"production 环境的 {endpoint_name} 必须使用 HTTPS")
            if self.s3_endpoint_url:
                parsed = urlparse(self.s3_endpoint_url)
                if parsed.scheme != "https" or not parsed.netloc:
                    raise ValueError("production 环境的 S3 endpoint 必须使用 HTTPS")
            deepseek_url = urlparse(self.deepseek_base_url)
            if deepseek_url.scheme != "https" or not deepseek_url.netloc:
                raise ValueError("production 环境的 DeepSeek endpoint 必须使用 HTTPS")
            database_query = parse_qs(
                database_endpoint.query,
                keep_blank_values=True,
            )
            if database_query.get("ssl") != ["verify-full"]:
                raise ValueError(
                    "production 数据库必须配置 ssl=verify-full 并校验证书与主机名"
                )
            redis_endpoint = urlparse(self.redis_url)
            if redis_endpoint.scheme != "rediss" or not redis_endpoint.hostname:
                raise ValueError(
                    "production Redis 必须使用 rediss:// 并校验证书与主机名"
                )
            redis_query = parse_qs(redis_endpoint.query, keep_blank_values=True)
            if {"ssl_cert_reqs", "ssl_check_hostname"} & set(redis_query):
                raise ValueError("production Redis TLS 验证参数禁止通过 URL 覆盖")
            if not encryption:
                raise ValueError("production 环境必须配置 S3 服务端加密")
            if not self.s3_require_versioning:
                raise ValueError("production 环境必须要求 S3 bucket versioning")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
