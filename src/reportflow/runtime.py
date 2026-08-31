from __future__ import annotations

from dataclasses import dataclass

from .config import Settings, get_settings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db import AsyncEngine, create_engine_and_session
from .queue import RedisStreamQueue
from .repositories import (
    AuditRepository,
    GenerationJobRepository,
    ImageAssetRepository,
    IdentityRepository,
    SecurityEventRepository,
    TemplateRepository,
)
from .storage import ObjectStore, build_object_store


@dataclass
class ProductionRuntime:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    object_store: ObjectStore
    queue: RedisStreamQueue
    templates: TemplateRepository
    identities: IdentityRepository
    jobs: GenerationJobRepository
    image_assets: ImageAssetRepository
    audits: AuditRepository
    security_events: SecurityEventRepository

    @classmethod
    def create(cls, settings: Settings | None = None) -> "ProductionRuntime":
        runtime_settings = settings or get_settings()
        queue = RedisStreamQueue(
            redis_url=runtime_settings.redis_url,
            stream=runtime_settings.queue_stream,
            group=runtime_settings.queue_group,
            consumer=runtime_settings.queue_consumer,
            socket_timeout=runtime_settings.redis_socket_timeout_seconds,
            socket_connect_timeout=runtime_settings.redis_socket_connect_timeout_seconds,
            dead_letter_stream=runtime_settings.queue_dead_letter_stream,
            dead_letter_maxlen=runtime_settings.queue_dead_letter_maxlen,
            max_delivery_attempts=runtime_settings.queue_max_delivery_attempts,
        )
        object_store = build_object_store(runtime_settings)
        engine, session_factory = create_engine_and_session(
            runtime_settings.database_url,
            pool_size=runtime_settings.database_pool_size,
            max_overflow=runtime_settings.database_max_overflow,
            pool_timeout=runtime_settings.database_pool_timeout_seconds,
            pool_recycle=runtime_settings.database_pool_recycle_seconds,
            connect_timeout=runtime_settings.database_connect_timeout_seconds,
            statement_timeout_ms=runtime_settings.database_statement_timeout_ms,
            lock_timeout_ms=runtime_settings.database_lock_timeout_ms,
            idle_transaction_timeout_ms=(
                runtime_settings.database_idle_transaction_timeout_ms
            ),
        )
        dual_idempotency_write_enabled = (
            runtime_settings.idempotency_key_storage_mode.strip().lower()
            == "dual"
        )
        return cls(
            settings=runtime_settings,
            engine=engine,
            session_factory=session_factory,
            object_store=object_store,
            queue=queue,
            templates=TemplateRepository(session_factory),
            identities=IdentityRepository(
                session_factory,
                allow_auto_provision=runtime_settings.identity_auto_provision,
            ),
            jobs=GenerationJobRepository(
                session_factory,
                store_raw_idempotency_keys=dual_idempotency_write_enabled,
                raw_idempotency_write_expires_at=(
                    runtime_settings.idempotency_dual_write_expires_at
                    if dual_idempotency_write_enabled
                    else None
                ),
            ),
            image_assets=ImageAssetRepository(session_factory),
            audits=AuditRepository(session_factory),
            security_events=SecurityEventRepository(session_factory),
        )

    async def close(self) -> None:
        try:
            await self.queue.close()
        finally:
            await self.engine.dispose()
