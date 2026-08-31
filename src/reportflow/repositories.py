from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .auth import Principal
from .db import (
    Artifact,
    AuditEvent,
    GenerationJob,
    GenerationJobImageAsset,
    ImageAsset,
    JobOutbox,
    Membership,
    SecurityEvent,
    Template,
    TemplateVersion,
    Tenant,
    User,
)
from .jobs import JobKind, JobStatus
from .idempotency import digest_idempotency_key, validate_idempotency_key


class RepositoryError(RuntimeError):
    pass


class IdempotencyConflict(RepositoryError):
    pass


class IdempotencyMigrationWindowExpired(RepositoryError):
    def __init__(self):
        super().__init__("幂等迁移双写窗口已结束")


class CapacityExceeded(RepositoryError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class RecordNotFound(RepositoryError):
    """Base class for a tenant-scoped resource lookup miss."""


class TemplateNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("模板不存在")


class TemplateVersionNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("模板版本不存在")


class ImageAssetNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("图片资产不存在或已过期")


class TenantNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("租户不存在")


class GenerationJobNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("生成任务不存在")


class ArtifactNotFound(RecordNotFound):
    def __init__(self):
        super().__init__("产物不存在")


class IdentityNotProvisioned(RepositoryError):
    pass


class JobLeaseLost(RepositoryError):
    pass


SessionFactory = async_sessionmaker[AsyncSession]
CAPACITY_ADVISORY_LOCK_KEY = 0x5265706F7274466C
ACTIVE_JOB_STATUSES = (
    JobStatus.queued.value,
    JobStatus.running.value,
    JobStatus.failed_retryable.value,
)


@dataclass(frozen=True)
class AuditContext:
    """Audit fields staged in the same transaction as a business mutation."""

    request_id: str
    action: str
    resource_type: str
    outcome: str
    actor_id: str | None = None
    metadata: dict[str, Any] | None = None


def _global_capacity_lock_statement():
    return text("SELECT pg_advisory_xact_lock(:lock_key)")


def _scoped_advisory_lock_key(namespace: str, resource_id: str) -> int:
    digest = hashlib.sha256(f"{namespace}:{resource_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _tenant_capacity_lock_statement(tenant_id: str):
    return text("SELECT pg_advisory_xact_lock(:lock_key)").bindparams(
        lock_key=_scoped_advisory_lock_key("tenant-capacity", tenant_id)
    )


def _template_version_lock_statement(template_id: str):
    return text("SELECT pg_advisory_xact_lock(:lock_key)").bindparams(
        lock_key=_scoped_advisory_lock_key("template-version", template_id)
    )


def _validate_cleanup_claim_token(claim_token: str) -> None:
    if not claim_token or len(claim_token) > 64:
        raise ValueError("cleanup claim token must contain 1 to 64 characters")


def _json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


def _stage_audit(
    session: AsyncSession,
    *,
    tenant_id: str,
    resource_id: str,
    audit: AuditContext | None,
    metadata: dict[str, Any] | None = None,
    outcome: str | None = None,
) -> None:
    if audit is None:
        return
    combined_metadata = {
        **_json_value(audit.metadata or {}),
        **_json_value(metadata or {}),
    }
    session.add(
        AuditEvent(
            tenant_id=tenant_id,
            actor_id=audit.actor_id,
            request_id=audit.request_id,
            action=audit.action,
            resource_type=audit.resource_type,
            resource_id=resource_id,
            outcome=outcome or audit.outcome,
            metadata_json=combined_metadata,
        )
    )


class IdentityRepository:
    """Synchronize a verified OIDC principal into local tenant identity rows."""

    _role_levels = {"member": 1, "editor": 2, "admin": 3}

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        allow_auto_provision: bool = True,
    ):
        self.session_factory = session_factory
        self.allow_auto_provision = allow_auto_provision

    async def effective_roles(self, tenant_id: str, user_id: str) -> tuple[str, ...]:
        async with self.session_factory() as session:
            result = await session.execute(
                select(Membership.role).where(
                    Membership.tenant_id == tenant_id,
                    Membership.user_id == user_id,
                )
            )
            role = result.scalar_one_or_none()
            if not isinstance(role, str) or role not in self._role_levels:
                raise IdentityNotProvisioned("用户尚未加入该租户")
            return (role,)


    async def ensure_principal(self, principal: Principal) -> str:
        role = max(
            (item for item in principal.roles if item in self._role_levels),
            key=self._role_levels.get,
            default="member",
        )
        for attempt in range(2):
            try:
                async with self.session_factory() as session:
                    tenant = await session.get(Tenant, principal.tenant_id)
                    if tenant is None:
                        if not self.allow_auto_provision:
                            raise IdentityNotProvisioned("租户尚未完成配置")
                        tenant = Tenant(
                            id=principal.tenant_id,
                            name=principal.tenant_id,
                        )
                        session.add(tenant)
                        await session.flush()

                    result = await session.execute(
                        select(User).where(User.subject == principal.subject)
                    )
                    user = result.scalar_one_or_none()
                    if user is None:
                        if not self.allow_auto_provision:
                            raise IdentityNotProvisioned("用户尚未完成配置")
                        user = User(subject=principal.subject, email=principal.email)
                        session.add(user)
                        await session.flush()
                    elif self.allow_auto_provision and principal.email and user.email != principal.email:
                        user.email = principal.email

                    result = await session.execute(
                        select(Membership).where(
                            Membership.tenant_id == principal.tenant_id,
                            Membership.user_id == user.id,
                        )
                    )
                    membership = result.scalar_one_or_none()
                    if membership is None:
                        if not self.allow_auto_provision:
                            raise IdentityNotProvisioned("用户尚未加入该租户")
                        session.add(
                            Membership(
                                tenant_id=principal.tenant_id,
                                user_id=user.id,
                                role=role,
                            )
                        )
                    elif self.allow_auto_provision and membership.role != role:
                        membership.role = role
                    await session.commit()
                    return user.id
            except IntegrityError:
                if attempt == 1:
                    raise
        raise RepositoryError("身份初始化失败")


class TemplateRepository:
    def __init__(self, session_factory: SessionFactory):
        self.session_factory = session_factory

    async def create_version(
        self,
        tenant_id: str,
        name: str,
        original_filename: str,
        original_object_key: str,
        original_sha256: str,
        original_size_bytes: int,
        parsed_document: Any,
        annotations: Any,
        form_schema: Any,
        template_id: str | None = None,
        audit: AuditContext | None = None,
    ) -> TemplateVersion:
        async with self.session_factory() as session:
            if template_id:
                if session.get_bind().dialect.name == "postgresql":
                    await session.execute(
                        _template_version_lock_statement(template_id)
                    )
                result = await session.execute(
                    select(Template).where(
                        Template.id == template_id,
                        Template.tenant_id == tenant_id,
                    )
                )
                template = result.scalar_one_or_none()
                if template is None:
                    raise TemplateNotFound()
            else:
                template = Template(tenant_id=tenant_id, name=name)
                session.add(template)
                await session.flush()

            result = await session.execute(
                select(func.max(TemplateVersion.version)).where(
                    TemplateVersion.template_id == template.id
                )
            )
            next_version = (result.scalar_one() or 0) + 1
            version = TemplateVersion(
                template_id=template.id,
                version=next_version,
                status="ready",
                original_object_key=original_object_key,
                original_filename=original_filename,
                original_sha256=original_sha256,
                original_size_bytes=original_size_bytes,
                parsed_document=_json_value(parsed_document),
                annotations=_json_value(annotations),
                form_schema=_json_value(form_schema),
            )
            session.add(version)
            await session.flush()
            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=version.id,
                audit=audit,
            )
            await session.commit()
            await session.refresh(version)
            return version

    async def get_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        include_archived: bool = False,
    ) -> TemplateVersion:
        async with self.session_factory() as session:
            filters = [
                TemplateVersion.id == version_id,
                Template.tenant_id == tenant_id,
            ]
            if not include_archived:
                filters.extend(
                    [
                        TemplateVersion.status == "ready",
                        TemplateVersion.archived_at.is_(None),
                    ]
                )
            result = await session.execute(
                select(TemplateVersion)
                .join(Template, Template.id == TemplateVersion.template_id)
                .where(*filters)
            )
            version = result.scalar_one_or_none()
            if version is None:
                raise TemplateVersionNotFound()
            return version

    async def get_version_for_job(
        self,
        tenant_id: str,
        version_id: str,
    ) -> TemplateVersion:
        return await self.get_version(
            tenant_id,
            version_id,
            include_archived=True,
        )

    async def list_versions(
        self,
        tenant_id: str,
        *,
        include_archived: bool = False,
        limit: int = 100,
    ) -> list[TemplateVersion]:
        if limit < 1 or limit > 500:
            raise ValueError("模板列表 limit 无效")
        async with self.session_factory() as session:
            filters = [Template.tenant_id == tenant_id]
            if not include_archived:
                filters.extend(
                    [
                        TemplateVersion.status == "ready",
                        TemplateVersion.archived_at.is_(None),
                    ]
                )
            result = await session.execute(
                select(TemplateVersion)
                .join(Template, Template.id == TemplateVersion.template_id)
                .where(*filters)
                .order_by(TemplateVersion.created_at.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def archive_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        now: datetime | None = None,
        audit: AuditContext | None = None,
    ) -> TemplateVersion:
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                select(TemplateVersion)
                .join(Template, Template.id == TemplateVersion.template_id)
                .where(
                    TemplateVersion.id == version_id,
                    Template.tenant_id == tenant_id,
                )
                .with_for_update(of=TemplateVersion)
            )
            version = result.scalar_one_or_none()
            if version is None:
                raise TemplateVersionNotFound()
            if version.status == "archived":
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=version.id,
                    audit=audit,
                    metadata={"changed": False},
                )
                await session.commit()
                return version
            if version.status != "ready" or version.archived_at is not None:
                raise RepositoryError("模板版本当前状态不可归档")
            version.status = "archived"
            version.archived_at = current_time
            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=version.id,
                audit=audit,
                metadata={"changed": True},
            )
            await session.commit()
            await session.refresh(version)
            return version

    async def save_version_annotations(
        self,
        tenant_id: str,
        version_id: str,
        annotations: list[Any],
        form_schema: Any,
        audit: AuditContext | None = None,
    ) -> TemplateVersion:
        async with self.session_factory() as session:
            result = await session.execute(
                select(TemplateVersion)
                .join(Template, Template.id == TemplateVersion.template_id)
                .where(
                    TemplateVersion.id == version_id,
                    Template.tenant_id == tenant_id,
                )
                .with_for_update(of=TemplateVersion)
            )
            version = result.scalar_one_or_none()
            if version is None:
                raise TemplateVersionNotFound()
            if version.status != "ready" or version.archived_at is not None:
                raise RepositoryError("归档模板版本不可修改")
            version.annotations = _json_value(annotations)
            version.form_schema = _json_value(form_schema)
            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=version.id,
                audit=audit,
            )
            await session.commit()
            await session.refresh(version)
            return version


class ImageAssetRepository:
    """Tenant-scoped metadata and lifecycle operations for uploaded images."""

    def __init__(self, session_factory: SessionFactory):
        self.session_factory = session_factory

    async def create(
        self,
        tenant_id: str,
        object_key: str,
        content_type: str,
        sha256: str,
        size_bytes: int,
        expires_at: datetime | None = None,
        audit: AuditContext | None = None,
    ) -> ImageAsset:
        async with self.session_factory() as session:
            asset = ImageAsset(
                tenant_id=tenant_id,
                object_key=object_key,
                content_type=content_type,
                sha256=sha256,
                size_bytes=size_bytes,
                expires_at=expires_at,
            )
            session.add(asset)
            await session.flush()
            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=asset.id,
                audit=audit,
            )
            await session.commit()
            await session.refresh(asset)
            return asset

    async def get_active(
        self,
        tenant_id: str,
        asset_id: str,
        *,
        now: datetime | None = None,
    ) -> ImageAsset:
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                select(ImageAsset).where(
                    ImageAsset.id == asset_id,
                    ImageAsset.tenant_id == tenant_id,
                    ImageAsset.deleted_at.is_(None),
                    ImageAsset.cleanup_claimed_at.is_(None),
                    or_(
                        ImageAsset.expires_at.is_(None),
                        ImageAsset.expires_at > current_time,
                    ),
                )
            )
            asset = result.scalar_one_or_none()
            if asset is None:
                raise ImageAssetNotFound()
            return asset

    async def claim_expired_unreferenced(
        self,
        *,
        claim_token: str,
        limit: int = 100,
        now: datetime | None = None,
        lease_seconds: int = 300,
    ) -> list[ImageAsset]:
        if limit < 1 or limit > 1000:
            raise ValueError("图片资产清理 limit 无效")
        if lease_seconds < 1:
            raise ValueError("图片资产清理 lease 无效")
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        stale_claim = current_time - timedelta(seconds=lease_seconds)
        async with self.session_factory() as session:
            result = await session.execute(
                select(ImageAsset)
                .where(
                    ImageAsset.expires_at.is_not(None),
                    ImageAsset.expires_at <= current_time,
                    ImageAsset.deleted_at.is_(None),
                    or_(
                        ImageAsset.cleanup_claimed_at.is_(None),
                        ImageAsset.cleanup_claimed_at <= stale_claim,
                    ),
                    ~exists().where(
                        GenerationJobImageAsset.asset_id == ImageAsset.id
                    ),
                )
                .order_by(ImageAsset.expires_at, ImageAsset.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            assets = list(result.scalars().all())
            for asset in assets:
                asset.cleanup_claimed_at = current_time
                asset.cleanup_claim_token = claim_token
            await session.commit()
            return assets

    async def renew_cleanup_claim(
        self,
        asset_id: str,
        tenant_id: str,
        *,
        claim_token: str,
        now: datetime | None = None,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                update(ImageAsset)
                .where(
                    ImageAsset.id == asset_id,
                    ImageAsset.tenant_id == tenant_id,
                    ImageAsset.deleted_at.is_(None),
                    ImageAsset.cleanup_claim_token == claim_token,
                )
                .values(cleanup_claimed_at=current_time)
            )
            await session.commit()
            return bool(result.rowcount)

    async def mark_deleted(
        self,
        asset_id: str,
        tenant_id: str,
        *,
        claim_token: str,
        now: datetime | None = None,
        audit: AuditContext | None = None,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                update(ImageAsset)
                .where(
                    ImageAsset.id == asset_id,
                    ImageAsset.tenant_id == tenant_id,
                    ImageAsset.deleted_at.is_(None),
                    ImageAsset.cleanup_claim_token == claim_token,
                )
                .values(
                    deleted_at=current_time,
                    cleanup_claimed_at=None,
                    cleanup_claim_token=None,
                )
            )
            changed = bool(result.rowcount)
            if changed:
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=asset_id,
                    audit=audit,
                )
            await session.commit()
            return changed

    async def release_cleanup_claim(
        self,
        asset_id: str,
        tenant_id: str,
        *,
        claim_token: str,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        async with self.session_factory() as session:
            result = await session.execute(
                update(ImageAsset)
                .where(
                    ImageAsset.id == asset_id,
                    ImageAsset.tenant_id == tenant_id,
                    ImageAsset.deleted_at.is_(None),
                    ImageAsset.cleanup_claim_token == claim_token,
                )
                .values(cleanup_claimed_at=None, cleanup_claim_token=None)
            )
            await session.commit()
            return bool(result.rowcount)


class GenerationJobRepository:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        store_raw_idempotency_keys: bool = False,
        raw_idempotency_write_expires_at: datetime | None = None,
    ):
        if store_raw_idempotency_keys:
            if (
                raw_idempotency_write_expires_at is None
                or raw_idempotency_write_expires_at.tzinfo is None
                or raw_idempotency_write_expires_at.utcoffset() is None
            ):
                raise ValueError("原始幂等键双写必须配置带时区截止时间")
            raw_idempotency_write_expires_at = (
                raw_idempotency_write_expires_at.astimezone(timezone.utc)
            )
        elif raw_idempotency_write_expires_at is not None:
            raise ValueError("digest-only 仓储不能配置原始幂等键截止时间")
        self.session_factory = session_factory
        self.store_raw_idempotency_keys = store_raw_idempotency_keys
        self.raw_idempotency_write_expires_at = raw_idempotency_write_expires_at

    def _raw_idempotency_key_for_storage(
        self,
        idempotency_key: str,
    ) -> str | None:
        if not self.store_raw_idempotency_keys:
            return None
        deadline = self.raw_idempotency_write_expires_at
        if deadline is None or datetime.now(timezone.utc) >= deadline:
            raise IdempotencyMigrationWindowExpired()
        return idempotency_key

    async def create_or_get(
        self,
        tenant_id: str,
        template_version_id: str,
        request_id: str,
        form_data: dict[str, Any],
        form_schema_snapshot: Any,
        annotation_snapshot: list[Any],
        idempotency_key: str | None,
        convert_pdf: bool = False,
        image_asset_ids: list[str] | None = None,
        max_active_jobs_per_tenant: int | None = None,
        max_active_jobs_global: int | None = None,
        audit: AuditContext | None = None,
    ) -> tuple[GenerationJob, bool]:
        normalized_asset_ids = sorted({str(item) for item in (image_asset_ids or [])})
        form_snapshot = _json_value(form_data)
        schema_snapshot = _json_value(form_schema_snapshot)
        annotations = _json_value(annotation_snapshot)
        idempotency_digest = None
        if idempotency_key is not None:
            idempotency_key = validate_idempotency_key(idempotency_key)
            idempotency_digest = digest_idempotency_key(idempotency_key)
        async with self.session_factory() as session:
            if idempotency_key:
                existing = await self._find_by_idempotency(
                    session,
                    tenant_id,
                    idempotency_key,
                )
                if existing is not None:
                    if (
                        existing.template_version_id != template_version_id
                        or existing.form_data != form_snapshot
                        or existing.form_schema_snapshot != schema_snapshot
                        or existing.annotation_snapshot != annotations
                        or existing.convert_pdf != convert_pdf
                    ):
                        raise IdempotencyConflict("Idempotency-Key 已用于另一组请求")
                    _stage_audit(
                        session,
                        tenant_id=tenant_id,
                        resource_id=existing.id,
                        audit=audit,
                        metadata={"created": False, "convert_pdf": convert_pdf},
                    )
                    await session.commit()
                    return existing, False

            if (
                max_active_jobs_per_tenant is not None
                or max_active_jobs_global is not None
            ):
                if (
                    max_active_jobs_global is not None
                    and session.get_bind().dialect.name == "postgresql"
                ):
                    await session.execute(
                        _global_capacity_lock_statement(),
                        {"lock_key": CAPACITY_ADVISORY_LOCK_KEY},
                    )
                if max_active_jobs_per_tenant is not None:
                    if session.get_bind().dialect.name == "postgresql":
                        await session.execute(
                            _tenant_capacity_lock_statement(tenant_id)
                        )
                    tenant = await session.execute(
                        select(Tenant.id).where(Tenant.id == tenant_id)
                    )
                    if tenant.scalar_one_or_none() is None:
                        raise TenantNotFound()
                if idempotency_key:
                    existing = await self._find_by_idempotency(
                        session,
                        tenant_id,
                        idempotency_key,
                    )
                    if existing is not None:
                        if (
                            existing.template_version_id != template_version_id
                            or existing.form_data != form_snapshot
                            or existing.form_schema_snapshot != schema_snapshot
                            or existing.annotation_snapshot != annotations
                            or existing.convert_pdf != convert_pdf
                        ):
                            raise IdempotencyConflict("Idempotency-Key 已用于另一组请求")
                        _stage_audit(
                            session,
                            tenant_id=tenant_id,
                            resource_id=existing.id,
                            audit=audit,
                            metadata={"created": False, "convert_pdf": convert_pdf},
                        )
                        await session.commit()
                        return existing, False
                if max_active_jobs_global is not None:
                    global_active_count = await session.scalar(
                        select(func.count(GenerationJob.id)).where(
                            GenerationJob.status.in_(ACTIVE_JOB_STATUSES)
                        )
                    )
                    if int(global_active_count or 0) >= max_active_jobs_global:
                        raise CapacityExceeded(
                            "global_active_jobs",
                            "系统活动生成任务已达上限",
                        )
                if max_active_jobs_per_tenant is not None:
                    tenant_active_count = await session.scalar(
                        select(func.count(GenerationJob.id)).where(
                            GenerationJob.tenant_id == tenant_id,
                            GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                        )
                    )
                    if int(tenant_active_count or 0) >= max_active_jobs_per_tenant:
                        raise CapacityExceeded(
                            "tenant_active_jobs",
                            "租户活动生成任务已达上限",
                        )

            active_version = await session.execute(
                select(TemplateVersion)
                .join(Template, Template.id == TemplateVersion.template_id)
                .where(
                    TemplateVersion.id == template_version_id,
                    Template.tenant_id == tenant_id,
                    TemplateVersion.status == "ready",
                    TemplateVersion.archived_at.is_(None),
                )
                .with_for_update(of=TemplateVersion)
            )
            if active_version.scalar_one_or_none() is None:
                raise TemplateVersionNotFound()

            assets: list[ImageAsset] = []
            if normalized_asset_ids:
                asset_result = await session.execute(
                    select(ImageAsset)
                    .where(
                        ImageAsset.tenant_id == tenant_id,
                        ImageAsset.id.in_(normalized_asset_ids),
                        ImageAsset.deleted_at.is_(None),
                        ImageAsset.cleanup_claimed_at.is_(None),
                        or_(
                            ImageAsset.expires_at.is_(None),
                            ImageAsset.expires_at > datetime.now(timezone.utc),
                        ),
                    )
                    .with_for_update()
                )
                assets = list(asset_result.scalars().all())
                if {asset.id for asset in assets} != set(normalized_asset_ids):
                    raise ImageAssetNotFound()

            job = GenerationJob(
                tenant_id=tenant_id,
                template_version_id=template_version_id,
                request_id=request_id,
                idempotency_key=(
                    self._raw_idempotency_key_for_storage(idempotency_key)
                    if idempotency_key is not None
                    else None
                ),
                idempotency_key_digest=idempotency_digest,
                form_data=form_snapshot,
                form_schema_snapshot=schema_snapshot,
                annotation_snapshot=annotations,
                status=JobStatus.queued.value,
                convert_pdf=convert_pdf,
            )
            session.add(job)
            try:
                await session.flush()
                for asset in assets:
                    session.add(
                        GenerationJobImageAsset(
                            job_id=job.id,
                            asset_id=asset.id,
                        )
                    )
                session.add(
                    JobOutbox(
                        job_id=job.id,
                        kind=JobKind.generate_report.value,
                        payload={"job_id": job.id, "kind": JobKind.generate_report.value},
                        status="pending",
                    )
                )
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=job.id,
                    audit=audit,
                    metadata={"created": True, "convert_pdf": convert_pdf},
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if not idempotency_key:
                    raise
                existing = await self._find_by_idempotency(
                    session,
                    tenant_id,
                    idempotency_key,
                )
                if existing is None:
                    raise
                if (
                    existing.template_version_id != template_version_id
                    or existing.form_data != form_snapshot
                    or existing.form_schema_snapshot != schema_snapshot
                    or existing.annotation_snapshot != annotations
                    or existing.convert_pdf != convert_pdf
                ):
                    raise IdempotencyConflict("Idempotency-Key 已用于另一组请求")
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=existing.id,
                    audit=audit,
                    metadata={"created": False, "convert_pdf": convert_pdf},
                )
                await session.commit()
                return existing, False
            await session.refresh(job)
            return job, True

    async def _find_by_idempotency(
        self,
        session: AsyncSession,
        tenant_id: str,
        idempotency_key: str,
    ) -> GenerationJob | None:
        result = await session.execute(
            select(GenerationJob).where(
                GenerationJob.tenant_id == tenant_id,
                or_(
                    GenerationJob.idempotency_key_digest
                    == digest_idempotency_key(idempotency_key),
                    and_(
                        GenerationJob.idempotency_key_digest.is_(None),
                        GenerationJob.idempotency_key == idempotency_key,
                    ),
                ),
            )
        )
        return result.scalar_one_or_none()

    async def get(self, tenant_id: str, job_id: str) -> GenerationJob:
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob).where(
                    GenerationJob.id == job_id,
                    GenerationJob.tenant_id == tenant_id,
                )
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            return job

    async def cancel(
        self,
        tenant_id: str,
        job_id: str,
        *,
        audit: AuditContext | None = None,
    ) -> tuple[GenerationJob, bool]:
        """Cancel an active job and fence any in-flight Worker commit.

        The row lock serializes cancellation against terminal writes. A queued
        outbox event is moved to the explicit canceled state so it cannot be
        published later; a concurrently published message remains harmless
        because canceled jobs are not claimable.
        """
        now = datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob)
                .where(
                    GenerationJob.id == job_id,
                    GenerationJob.tenant_id == tenant_id,
                )
                .with_for_update()
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            if job.status == JobStatus.canceled.value:
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=job.id,
                    audit=audit,
                    metadata={"changed": False},
                    outcome="already_canceled",
                )
                await session.commit()
                return job, False
            if job.status not in ACTIVE_JOB_STATUSES:
                raise RepositoryError("终态生成任务不能取消")

            job.status = JobStatus.canceled.value
            job.error_code = "GENERATION_CANCELED"
            job.error_message = "生成任务已取消"
            job.canceled_at = now
            job.lease_token = None
            job.lease_expires_at = None
            job.updated_at = now
            await session.execute(
                delete(GenerationJobImageAsset).where(
                    GenerationJobImageAsset.job_id == job_id
                )
            )
            outbox_result = await session.execute(
                select(JobOutbox)
                .where(JobOutbox.job_id == job_id)
                .with_for_update()
            )
            outbox = outbox_result.scalar_one_or_none()
            if outbox is not None and outbox.status in {"pending", "publishing"}:
                outbox.status = "canceled"
                outbox.locked_until = None
                outbox.last_error = None
                outbox.updated_at = now

            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=job.id,
                audit=audit,
                metadata={"changed": True},
                outcome="success",
            )
            await session.commit()
            await session.refresh(job)
            return job, True

    async def get_by_id(self, job_id: str) -> GenerationJob:
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob).where(GenerationJob.id == job_id)
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            return job

    async def operational_metrics(self) -> dict[str, float]:
        active_statuses = (
            JobStatus.queued.value,
            JobStatus.running.value,
            JobStatus.failed_retryable.value,
        )
        async with self.session_factory() as session:
            oldest_result = await session.execute(
                select(func.min(GenerationJob.created_at)).where(
                    GenerationJob.status.in_(active_statuses)
                )
            )
            oldest = oldest_result.scalar_one_or_none()
            if oldest is None:
                oldest_age = 0.0
            else:
                if oldest.tzinfo is None:
                    oldest = oldest.replace(tzinfo=timezone.utc)
                oldest_age = max(
                    0.0,
                    (datetime.now(timezone.utc) - oldest).total_seconds(),
                )

            failed_result = await session.execute(
                select(func.count(GenerationJob.id)).where(
                    GenerationJob.status == JobStatus.failed_final.value
                )
            )
            outbox_result = await session.execute(
                select(func.count(JobOutbox.id)).where(
                    JobOutbox.status.in_(("pending", "publishing"))
                )
            )
            return {
                "oldest_active_age_seconds": oldest_age,
                "failed_final": float(failed_result.scalar_one() or 0),
                "outbox_pending": float(outbox_result.scalar_one() or 0),
            }

    async def claim_running(
        self,
        job_id: str,
        lease_token: str,
        stale_after_seconds: int = 300,
    ) -> tuple[GenerationJob, bool]:
        if not lease_token or len(lease_token) > 64:
            raise ValueError("任务 lease token 无效")
        now = datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob).where(GenerationJob.id == job_id).with_for_update()
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            claimable = job.status in {
                JobStatus.queued.value,
                JobStatus.failed_retryable.value,
            }
            if job.status == JobStatus.running.value:
                lease_expires_at = job.lease_expires_at
                if lease_expires_at is not None:
                    if lease_expires_at.tzinfo is None:
                        lease_expires_at = lease_expires_at.replace(tzinfo=timezone.utc)
                    claimable = lease_expires_at <= now
                elif job.updated_at is not None:
                    # Rolling-upgrade compatibility for jobs claimed by a
                    # pre-lease Worker before migration 0008 was deployed.
                    updated_at = job.updated_at
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    claimable = updated_at <= now - timedelta(
                        seconds=stale_after_seconds
                    )
            if not claimable:
                return job, False
            job.status = JobStatus.running.value
            job.attempts += 1
            job.lease_token = lease_token
            job.lease_expires_at = now + timedelta(seconds=stale_after_seconds)
            await session.commit()
            await session.refresh(job)
            return job, True

    async def mark_running(self, job_id: str) -> GenerationJob:
        job, _ = await self.claim_running(job_id, uuid4().hex)
        return job

    async def heartbeat_running(
        self,
        job_id: str,
        lease_token: str,
        lease_seconds: int,
    ) -> bool:
        now = datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job_id,
                    GenerationJob.status == JobStatus.running.value,
                    GenerationJob.lease_token == lease_token,
                    GenerationJob.lease_expires_at.is_not(None),
                    GenerationJob.lease_expires_at > now,
                )
                .values(
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                    updated_at=now,
                )
            )
            await session.commit()
            return bool(result.rowcount)

    async def claim_outbox_batch(
        self,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[JobOutbox]:
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(seconds=lease_seconds)
        async with self.session_factory() as session:
            result = await session.execute(
                select(JobOutbox)
                .where(
                    or_(
                        and_(
                            JobOutbox.status == "pending",
                            JobOutbox.available_at <= now,
                        ),
                        and_(
                            JobOutbox.status == "publishing",
                            JobOutbox.locked_until.is_not(None),
                            JobOutbox.locked_until <= now,
                        ),
                    )
                )
                .order_by(JobOutbox.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            events = list(result.scalars().all())
            for event in events:
                event.status = "publishing"
                event.attempts += 1
                event.locked_until = lease_until
            await session.commit()
            return events

    async def mark_outbox_published(self, outbox_id: str, message_id: str) -> None:
        async with self.session_factory() as session:
            result = await session.execute(
                select(JobOutbox).where(JobOutbox.id == outbox_id).with_for_update()
            )
            event = result.scalar_one_or_none()
            if event is None or event.status == "published":
                return
            event.status = "published"
            event.published_at = datetime.now(timezone.utc)
            event.published_message_id = message_id[:128]
            event.locked_until = None
            event.last_error = None
            await session.commit()

    async def mark_outbox_published_for_job(self, job_id: str, message_id: str) -> None:
        async with self.session_factory() as session:
            result = await session.execute(
                select(JobOutbox).where(JobOutbox.job_id == job_id).with_for_update()
            )
            event = result.scalar_one_or_none()
            if event is None or event.status == "published":
                return
            event.status = "published"
            event.published_at = datetime.now(timezone.utc)
            event.published_message_id = message_id[:128]
            event.locked_until = None
            event.last_error = None
            await session.commit()

    async def mark_outbox_failed(self, outbox_id: str, error: str) -> None:
        async with self.session_factory() as session:
            result = await session.execute(
                select(JobOutbox).where(JobOutbox.id == outbox_id).with_for_update()
            )
            event = result.scalar_one_or_none()
            if event is None or event.status in {"published", "canceled"}:
                return
            delay_seconds = min(300, 2 ** min(max(event.attempts - 1, 0), 8))
            event.status = "pending"
            event.available_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
            event.locked_until = None
            event.last_error = error[:500]
            await session.commit()

    async def mark_failed(
        self,
        job_id: str,
        error_code: str,
        error_message: str,
        retryable: bool,
        *,
        lease_token: str,
        audit: AuditContext | None = None,
    ) -> GenerationJob:
        now = datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob).where(GenerationJob.id == job_id).with_for_update()
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            lease_expires_at = job.lease_expires_at
            if lease_expires_at is not None and lease_expires_at.tzinfo is None:
                lease_expires_at = lease_expires_at.replace(tzinfo=timezone.utc)
            if (
                job.status != JobStatus.running.value
                or job.lease_token != lease_token
                or lease_expires_at is None
                or lease_expires_at <= now
            ):
                raise JobLeaseLost("生成任务租约已失效")
            job.status = (
                JobStatus.failed_retryable.value
                if retryable
                else JobStatus.failed_final.value
            )
            job.error_code = error_code
            job.error_message = error_message
            job.lease_token = None
            job.lease_expires_at = None
            if not retryable:
                await session.execute(
                    delete(GenerationJobImageAsset).where(
                        GenerationJobImageAsset.job_id == job_id
                    )
                )
            if retryable:
                outbox_result = await session.execute(
                    select(JobOutbox).where(JobOutbox.job_id == job_id).with_for_update()
                )
                outbox = outbox_result.scalar_one_or_none()
                if outbox is not None:
                    delay_seconds = min(300, 2 ** min(max(job.attempts - 1, 0), 8))
                    outbox.status = "pending"
                    outbox.available_at = datetime.now(timezone.utc) + timedelta(
                        seconds=delay_seconds
                    )
                    outbox.locked_until = None
                    outbox.last_error = error_message[:500]
            _stage_audit(
                session,
                tenant_id=job.tenant_id,
                resource_id=job.id,
                audit=audit,
                metadata={"retryable": retryable, "status": job.status},
            )
            await session.commit()
            await session.refresh(job)
            return job

    async def get_artifact(self, tenant_id: str, artifact_id: str) -> Artifact:
        async with self.session_factory() as session:
            result = await session.execute(
                select(Artifact).where(
                    Artifact.id == artifact_id,
                    Artifact.tenant_id == tenant_id,
                    Artifact.deleted_at.is_(None),
                )
            )
            artifact = result.scalar_one_or_none()
            if artifact is None:
                raise ArtifactNotFound()
            if artifact.expires_at is not None:
                expires_at = artifact.expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at <= datetime.now(timezone.utc):
                    raise ArtifactNotFound()
            return artifact

    async def claim_expired_artifacts(
        self,
        *,
        claim_token: str,
        limit: int = 100,
        now: datetime | None = None,
        lease_seconds: int = 300,
    ) -> list[Artifact]:
        if limit < 1 or limit > 1000:
            raise ValueError("产物清理 limit 无效")
        if lease_seconds < 1:
            raise ValueError("产物清理 lease 无效")
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        stale_claim = current_time - timedelta(seconds=lease_seconds)
        async with self.session_factory() as session:
            result = await session.execute(
                select(Artifact)
                .where(
                    Artifact.expires_at.is_not(None),
                    Artifact.expires_at <= current_time,
                    Artifact.deleted_at.is_(None),
                    or_(
                        Artifact.cleanup_claimed_at.is_(None),
                        Artifact.cleanup_claimed_at <= stale_claim,
                    ),
                )
                .order_by(Artifact.expires_at, Artifact.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            artifacts = list(result.scalars().all())
            for artifact in artifacts:
                artifact.cleanup_claimed_at = current_time
                artifact.cleanup_claim_token = claim_token
            await session.commit()
            return artifacts

    async def renew_artifact_cleanup_claim(
        self,
        artifact_id: str,
        tenant_id: str,
        *,
        claim_token: str,
        now: datetime | None = None,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                update(Artifact)
                .where(
                    Artifact.id == artifact_id,
                    Artifact.tenant_id == tenant_id,
                    Artifact.deleted_at.is_(None),
                    Artifact.cleanup_claim_token == claim_token,
                )
                .values(cleanup_claimed_at=current_time)
            )
            await session.commit()
            return bool(result.rowcount)

    async def mark_artifact_deleted(
        self,
        artifact_id: str,
        tenant_id: str,
        *,
        claim_token: str,
        now: datetime | None = None,
        audit: AuditContext | None = None,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        current_time = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            result = await session.execute(
                update(Artifact)
                .where(
                    Artifact.id == artifact_id,
                    Artifact.tenant_id == tenant_id,
                    Artifact.expires_at.is_not(None),
                    Artifact.expires_at <= current_time,
                    Artifact.deleted_at.is_(None),
                    Artifact.cleanup_claim_token == claim_token,
                )
                .values(
                    deleted_at=current_time,
                    cleanup_claimed_at=None,
                    cleanup_claim_token=None,
                )
            )
            changed = bool(result.rowcount)
            if changed:
                _stage_audit(
                    session,
                    tenant_id=tenant_id,
                    resource_id=artifact_id,
                    audit=audit,
                )
            await session.commit()
            return changed

    async def release_artifact_cleanup_claim(
        self,
        artifact_id: str,
        tenant_id: str,
        *,
        claim_token: str,
    ) -> bool:
        _validate_cleanup_claim_token(claim_token)
        async with self.session_factory() as session:
            result = await session.execute(
                update(Artifact)
                .where(
                    Artifact.id == artifact_id,
                    Artifact.tenant_id == tenant_id,
                    Artifact.deleted_at.is_(None),
                    Artifact.cleanup_claim_token == claim_token,
                )
                .values(cleanup_claimed_at=None, cleanup_claim_token=None)
            )
            await session.commit()
            return bool(result.rowcount)


    async def mark_succeeded(
        self,
        job_id: str,
        tenant_id: str,
        object_key: str,
        filename: str,
        content_type: str,
        sha256: str,
        size_bytes: int,
        lease_token: str,
        expires_at: datetime | None = None,
        audit: AuditContext | None = None,
    ) -> tuple[GenerationJob, Artifact]:
        async with self.session_factory() as session:
            result = await session.execute(
                select(GenerationJob).where(
                    GenerationJob.id == job_id,
                    GenerationJob.tenant_id == tenant_id,
                ).with_for_update()
            )
            job = result.scalar_one_or_none()
            if job is None:
                raise GenerationJobNotFound()
            now = datetime.now(timezone.utc)
            lease_expires_at = job.lease_expires_at
            if lease_expires_at is not None and lease_expires_at.tzinfo is None:
                lease_expires_at = lease_expires_at.replace(tzinfo=timezone.utc)
            if (
                job.status != JobStatus.running.value
                or job.lease_token != lease_token
                or lease_expires_at is None
                or lease_expires_at <= now
            ):
                raise JobLeaseLost("生成任务租约已失效")

            artifact = Artifact(
                job_id=job_id,
                tenant_id=tenant_id,
                object_key=object_key,
                filename=filename,
                content_type=content_type,
                sha256=sha256,
                size_bytes=size_bytes,
                expires_at=expires_at,
            )
            session.add(artifact)
            await session.flush()
            job.artifact_id = artifact.id
            job.status = JobStatus.succeeded.value
            job.error_code = None
            job.error_message = None
            job.lease_token = None
            job.lease_expires_at = None
            await session.execute(
                delete(GenerationJobImageAsset).where(
                    GenerationJobImageAsset.job_id == job_id
                )
            )
            _stage_audit(
                session,
                tenant_id=tenant_id,
                resource_id=job.id,
                audit=audit,
                metadata={"artifact_id": artifact.id},
            )
            await session.commit()
            # expire_on_commit=False and all fields needed by the caller are
            # populated before commit; avoid a post-commit refresh that could
            # raise after the metadata is already durable.
            return job, artifact


class AuditRepository:
    def __init__(self, session_factory: SessionFactory):
        self.session_factory = session_factory

    async def append(
        self,
        tenant_id: str,
        request_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: str,
        actor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        async with self.session_factory() as session:
            event = AuditEvent(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome=outcome,
                metadata_json=metadata or {},
            )
            session.add(event)
            await session.commit()
            # Keep append-only audit tables write-only for the runtime role.
            # Client-side IDs and submitted fields are already present and
            # callers do not require a post-commit database read.
            return event


class SecurityEventRepository:
    """Persist security outcomes without requiring a tenant to be known."""

    def __init__(self, session_factory: SessionFactory):
        self.session_factory = session_factory

    async def append(
        self,
        *,
        tenant_id: str | None,
        request_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: str,
        actor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SecurityEvent:
        async with self.session_factory() as session:
            event = SecurityEvent(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id[:128],
                outcome=outcome,
                metadata_json=metadata or {},
            )
            session.add(event)
            await session.commit()
            # Keep append-only audit tables write-only for the runtime role.
            # Client-side IDs and submitted fields are already present and
            # callers do not require a post-commit database read.
            return event
