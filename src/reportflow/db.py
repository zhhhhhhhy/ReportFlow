from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    text,
    UniqueConstraint,
    func,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _id() -> str:
    return str(uuid4())


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    subject: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_membership_tenant_user"),
        CheckConstraint("role IN ('member', 'editor', 'admin')", name="ck_membership_role"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")


class Template(Base):
    __tablename__ = "templates"
    __table_args__ = (Index("ix_templates_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TemplateVersion(Base):
    __tablename__ = "template_versions"
    __table_args__ = (
        UniqueConstraint("template_id", "version", name="uq_template_version"),
        CheckConstraint("status IN ('ready', 'archived')", name="ck_template_version_status"),
        CheckConstraint(
            "(status = 'ready' AND archived_at IS NULL) OR "
            "(status = 'archived' AND archived_at IS NOT NULL)",
            name="ck_template_archive_timestamp",
        ),
        CheckConstraint("version > 0", name="ck_template_version_positive"),
        CheckConstraint("original_size_bytes >= 0", name="ck_template_original_size_nonnegative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    template_id: Mapped[str] = mapped_column(ForeignKey("templates.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ready")
    original_object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    original_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    original_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    parsed_document: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    annotations: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    form_schema: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GenerationJob(Base):
    __tablename__ = "generation_jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_generation_tenant_idempotency"),
        Index(
            "ux_generation_tenant_idempotency_digest",
            "tenant_id",
            "idempotency_key_digest",
            unique=True,
        ),
        Index("ix_generation_jobs_status_updated", "status", "updated_at"),
        Index("ix_generation_jobs_status_created", "status", "created_at"),
        Index("ix_generation_jobs_lease_expiry", "status", "lease_expires_at"),
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed_retryable', 'failed_final', 'canceled')", name="ck_generation_job_status"),
        CheckConstraint("attempts >= 0", name="ck_generation_job_attempts_nonnegative"),
        CheckConstraint(
            "idempotency_key_digest IS NULL OR "
            "(length(idempotency_key_digest) = 64 AND "
            "idempotency_key_digest = lower(idempotency_key_digest))",
            name="ck_generation_job_idempotency_digest",
        ),
        CheckConstraint(
            "(status = 'canceled' AND canceled_at IS NOT NULL) OR "
            "(status <> 'canceled' AND canceled_at IS NULL)",
            name="ck_generation_job_cancel_timestamp",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    template_version_id: Mapped[str] = mapped_column(ForeignKey("template_versions.id"), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    idempotency_key_digest: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    convert_pdf: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    form_data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    form_schema_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    annotation_snapshot: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    artifact_id: Mapped[str | None] = mapped_column(String(36))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class JobOutbox(Base):
    __tablename__ = "job_outbox"
    __table_args__ = (
        UniqueConstraint("job_id", name="uq_job_outbox_job"),
        Index("ix_job_outbox_dispatch", "status", "available_at"),
        CheckConstraint("status IN ('pending', 'publishing', 'published', 'canceled')", name="ck_job_outbox_status"),
        CheckConstraint("attempts >= 0", name="ck_job_outbox_attempts_nonnegative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    job_id: Mapped[str] = mapped_column(ForeignKey("generation_jobs.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_message_id: Mapped[str | None] = mapped_column(String(128))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        Index("ix_artifacts_job_created", "job_id", "created_at"),
        Index(
            "ix_artifacts_cleanup_claim",
            "deleted_at",
            "expires_at",
            "cleanup_claimed_at",
        ),
        CheckConstraint("size_bytes >= 0", name="ck_artifact_size_nonnegative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    job_id: Mapped[str] = mapped_column(ForeignKey("generation_jobs.id"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_claim_token: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ImageAsset(Base):
    __tablename__ = "image_assets"
    __table_args__ = (
        Index("ix_image_assets_tenant_created", "tenant_id", "created_at"),
        Index(
            "ix_image_assets_cleanup_claim",
            "deleted_at",
            "expires_at",
            "cleanup_claimed_at",
        ),
        CheckConstraint("size_bytes > 0", name="ck_image_asset_size_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_claim_token: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GenerationJobImageAsset(Base):
    __tablename__ = "generation_job_image_assets"
    __table_args__ = (
        UniqueConstraint("job_id", "asset_id", name="uq_generation_job_image_asset"),
        Index("ix_generation_job_image_assets_asset", "asset_id"),
    )

    job_id: Mapped[str] = mapped_column(ForeignKey("generation_jobs.id"), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("image_assets.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SecurityEvent(Base):
    """Durable security decisions, including requests without a tenant."""

    __tablename__ = "security_events"
    __table_args__ = (
        Index("ix_security_events_tenant_created", "tenant_id", "created_at"),
        Index("ix_security_events_action_created", "action", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"))
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def postgresql_connect_args(
    *,
    connect_timeout: float,
    statement_timeout_ms: int,
    lock_timeout_ms: int,
    idle_transaction_timeout_ms: int,
) -> dict:
    if connect_timeout <= 0:
        raise ValueError("数据库连接超时必须大于 0")
    if min(statement_timeout_ms, lock_timeout_ms, idle_transaction_timeout_ms) <= 0:
        raise ValueError("数据库服务端超时必须大于 0")
    if lock_timeout_ms > statement_timeout_ms:
        raise ValueError("数据库 lock timeout 不能高于 statement timeout")
    return {
        "timeout": connect_timeout,
        "server_settings": {
            "statement_timeout": str(statement_timeout_ms),
            "lock_timeout": str(lock_timeout_ms),
            "idle_in_transaction_session_timeout": str(
                idle_transaction_timeout_ms
            ),
            "application_name": "reportflow",
        },
    }


def create_engine_and_session(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    pool_timeout: int = 30,
    pool_recycle: int = 1800,
    connect_timeout: float = 10.0,
    statement_timeout_ms: int = 30_000,
    lock_timeout_ms: int = 5_000,
    idle_transaction_timeout_ms: int = 30_000,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine_options = {
        "pool_pre_ping": True,
        "pool_recycle": pool_recycle,
    }
    if not database_url.startswith(("sqlite://", "sqlite+")):
        engine_options.update(
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            connect_args=postgresql_connect_args(
                connect_timeout=connect_timeout,
                statement_timeout_ms=statement_timeout_ms,
                lock_timeout_ms=lock_timeout_ms,
                idle_transaction_timeout_ms=idle_transaction_timeout_ms,
            ),
        )
    engine = create_async_engine(database_url, **engine_options)
    if database_url.startswith(("sqlite://", "sqlite+")):
        @event.listens_for(engine.sync_engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine, async_sessionmaker(engine, expire_on_commit=False)


EXPECTED_SCHEMA_REVISION = "0011_idempotency_digest"

RUNTIME_TABLE_PRIVILEGE_POLICY: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "alembic_version": (
        ("SELECT",),
        ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "tenants": (
        ("SELECT",),
        ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "users": (
        ("SELECT",),
        ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "memberships": (
        ("SELECT",),
        ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "templates": (
        ("SELECT", "INSERT"),
        ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "template_versions": (
        ("SELECT", "INSERT", "UPDATE"),
        ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "generation_jobs": (
        ("SELECT", "INSERT", "UPDATE"),
        ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "job_outbox": (
        ("SELECT", "INSERT", "UPDATE"),
        ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "artifacts": (
        ("SELECT", "INSERT", "UPDATE"),
        ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "image_assets": (
        ("SELECT", "INSERT", "UPDATE"),
        ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "generation_job_image_assets": (
        ("SELECT", "INSERT", "DELETE"),
        ("UPDATE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "audit_events": (
        ("INSERT",),
        ("SELECT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
    "security_events": (
        ("INSERT",),
        ("SELECT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    ),
}

IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY: dict[
    str, tuple[tuple[str, ...], tuple[str, ...]]
] = {
    table_name: (
        (),
        (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        ),
    )
    for table_name in RUNTIME_TABLE_PRIVILEGE_POLICY
}
IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY.update(
    {
        "tenants": (
            ("SELECT", "INSERT", "UPDATE"),
            ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        ),
        "users": (
            ("SELECT", "INSERT", "UPDATE"),
            ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        ),
        "memberships": (
            ("SELECT", "INSERT", "UPDATE", "DELETE"),
            ("TRUNCATE", "REFERENCES", "TRIGGER"),
        ),
        "audit_events": (
            ("INSERT",),
            ("SELECT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        ),
    }
)


async def ping_database(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def count_raw_idempotency_keys(engine: AsyncEngine) -> int:
    """Count legacy client keys without returning or logging their values."""
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT count(*) FROM generation_jobs "
                    "WHERE idempotency_key IS NOT NULL"
                )
            )
            return int(result.scalar_one())
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("原始幂等键残留状态不可验证") from exc


async def apply_database_role_grants(
    engine: AsyncEngine,
    *,
    runtime_role: str,
    identity_provisioner_role: str,
    backup_role: str,
) -> None:
    """Revoke ambient access and grant each production role only its required DML."""
    target_roles = (runtime_role, identity_provisioner_role, backup_role)
    if len(set(target_roles)) != len(target_roles):
        raise ValueError("数据库目标角色必须彼此不同")
    try:
        async with engine.begin() as connection:
            current_role = (
                await connection.execute(text("SELECT current_user"))
            ).scalar_one()
            database_name = (
                await connection.execute(text("SELECT current_database()"))
            ).scalar_one()
            if current_role in target_roles:
                raise RuntimeError("迁移角色不能复用运行时、身份预置或备份角色")
            role_exists_query = text(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role_name)"
            )
            for role_name in target_roles:
                result = await connection.execute(
                    role_exists_query,
                    {"role_name": role_name},
                )
                if result.scalar_one() is not True:
                    raise RuntimeError("数据库最小权限策略所需角色不存在")

            preparer = connection.dialect.identifier_preparer
            quoted_database = preparer.quote_identifier(database_name)
            quoted_roles = [preparer.quote_identifier(role) for role in target_roles]
            quoted_runtime = quoted_roles[0]
            quoted_provisioner = quoted_roles[1]
            quoted_backup = quoted_roles[2]
            all_tables = ", ".join(
                f'public.{preparer.quote_identifier(table_name)}'
                for table_name in RUNTIME_TABLE_PRIVILEGE_POLICY
            )

            statements = [
                f"REVOKE CREATE, TEMPORARY ON DATABASE {quoted_database} FROM PUBLIC",
                "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
                "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM PUBLIC",
                "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "REVOKE ALL PRIVILEGES ON TABLES FROM PUBLIC",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "REVOKE ALL PRIVILEGES ON SEQUENCES FROM PUBLIC",
            ]
            for quoted_role in quoted_roles:
                statements.extend(
                    (
                        f"REVOKE ALL PRIVILEGES ON DATABASE {quoted_database} "
                        f"FROM {quoted_role}",
                        f"GRANT CONNECT ON DATABASE {quoted_database} TO {quoted_role}",
                        f"REVOKE ALL PRIVILEGES ON SCHEMA public FROM {quoted_role}",
                        f"GRANT USAGE ON SCHEMA public TO {quoted_role}",
                        "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public "
                        f"FROM {quoted_role}",
                        "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public "
                        f"FROM {quoted_role}",
                    )
                )
            for table_name, (required, _forbidden) in (
                RUNTIME_TABLE_PRIVILEGE_POLICY.items()
            ):
                quoted_table = f"public.{preparer.quote_identifier(table_name)}"
                statements.append(
                    f"GRANT {', '.join(required)} ON TABLE {quoted_table} "
                    f"TO {quoted_runtime}"
                )
            for table_name, (required, _forbidden) in (
                IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY.items()
            ):
                if not required:
                    continue
                quoted_table = f"public.{preparer.quote_identifier(table_name)}"
                statements.append(
                    f"GRANT {', '.join(required)} ON TABLE {quoted_table} "
                    f"TO {quoted_provisioner}"
                )
            statements.extend(
                (
                    f"GRANT SELECT ON TABLE {all_tables} TO {quoted_backup}",
                    "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public "
                    f"TO {quoted_backup}",
                )
            )
            for statement in statements:
                await connection.execute(text(statement))
    except (RuntimeError, ValueError):
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("数据库最小权限策略应用失败") from exc


async def verify_runtime_database_privileges(engine: AsyncEngine) -> None:
    """Fail deployment unless the application role has exact least privileges."""
    try:
        async with engine.connect() as connection:
            privileged_role = await connection.execute(
                text(
                    "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR "
                    "rolreplication OR rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
            if privileged_role.scalar_one() is not False:
                raise RuntimeError("数据库运行时角色包含高权限属性")

            scoped_checks = (
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'CONNECT')",
                    True,
                ),
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'CREATE')",
                    False,
                ),
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'TEMPORARY')",
                    False,
                ),
                (
                    "SELECT has_schema_privilege(current_user, 'public', 'USAGE')",
                    True,
                ),
                (
                    "SELECT has_schema_privilege(current_user, 'public', 'CREATE')",
                    False,
                ),
            )
            for statement, expected in scoped_checks:
                result = await connection.execute(text(statement))
                if result.scalar_one() is not expected:
                    raise RuntimeError(
                        "数据库运行时角色的 database/schema 权限不符合策略"
                    )

            privilege_query = text(
                "SELECT has_table_privilege("
                "current_user, CAST(:table_name AS text), CAST(:privilege AS text))"
            )
            for table_name, (required, forbidden) in (
                RUNTIME_TABLE_PRIVILEGE_POLICY.items()
            ):
                qualified_name = f"public.{table_name}"
                for privilege in required:
                    result = await connection.execute(
                        privilege_query,
                        {"table_name": qualified_name, "privilege": privilege},
                    )
                    if result.scalar_one() is not True:
                        raise RuntimeError("数据库运行时角色缺少必需的表权限")
                for privilege in forbidden:
                    result = await connection.execute(
                        privilege_query,
                        {"table_name": qualified_name, "privilege": privilege},
                    )
                    if result.scalar_one() is not False:
                        raise RuntimeError("数据库运行时角色包含禁止的表权限")
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("数据库运行时角色权限不可验证") from exc


async def verify_identity_provisioner_database_privileges(
    engine: AsyncEngine,
) -> None:
    """Fail before identity mutation unless the ephemeral role is exact."""
    try:
        async with engine.connect() as connection:
            privileged_role = await connection.execute(
                text(
                    "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR "
                    "rolreplication OR rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
            if privileged_role.scalar_one() is not False:
                raise RuntimeError("数据库身份预置角色包含高权限属性")
            scoped_checks = (
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'CONNECT')",
                    True,
                ),
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'CREATE')",
                    False,
                ),
                (
                    "SELECT has_database_privilege("
                    "current_user, current_database(), 'TEMPORARY')",
                    False,
                ),
                (
                    "SELECT has_schema_privilege(current_user, 'public', 'USAGE')",
                    True,
                ),
                (
                    "SELECT has_schema_privilege(current_user, 'public', 'CREATE')",
                    False,
                ),
            )
            for statement, expected in scoped_checks:
                result = await connection.execute(text(statement))
                if result.scalar_one() is not expected:
                    raise RuntimeError(
                        "数据库身份预置角色的 database/schema 权限不符合策略"
                    )
            privilege_query = text(
                "SELECT has_table_privilege("
                "current_user, CAST(:table_name AS text), CAST(:privilege AS text))"
            )
            for table_name, (required, forbidden) in (
                IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY.items()
            ):
                qualified_name = f"public.{table_name}"
                for privilege in required:
                    result = await connection.execute(
                        privilege_query,
                        {"table_name": qualified_name, "privilege": privilege},
                    )
                    if result.scalar_one() is not True:
                        raise RuntimeError("数据库身份预置角色缺少必需的表权限")
                for privilege in forbidden:
                    result = await connection.execute(
                        privilege_query,
                        {"table_name": qualified_name, "privilege": privilege},
                    )
                    if result.scalar_one() is not False:
                        raise RuntimeError("数据库身份预置角色包含禁止的表权限")
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("数据库身份预置角色权限不可验证") from exc


async def verify_schema_revision(
    engine: AsyncEngine,
    expected_revision: str = EXPECTED_SCHEMA_REVISION,
) -> None:
    """Fail readiness unless the database has exactly the application schema head."""
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT version_num FROM alembic_version"))
            revisions = list(result.scalars().all())
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("数据库迁移版本不可读取") from exc
    if revisions != [expected_revision]:
        raise RuntimeError(
            f"数据库迁移版本不匹配: expected={expected_revision}, actual={revisions}"
        )
