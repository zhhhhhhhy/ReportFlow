#!/usr/bin/env python3
"""Upgrade the schema and atomically reapply the production database role grants."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config

from reportflow.config import DatabaseMigrationSettings
from reportflow.db import apply_database_role_grants, create_engine_and_session


async def apply_grants(settings: DatabaseMigrationSettings) -> None:
    engine, _session_factory = create_engine_and_session(
        settings.database_url,
        pool_size=1,
        max_overflow=0,
        connect_timeout=settings.database_connect_timeout_seconds,
        statement_timeout_ms=settings.database_migration_statement_timeout_ms,
        lock_timeout_ms=settings.database_migration_lock_timeout_ms,
        idle_transaction_timeout_ms=settings.database_idle_transaction_timeout_ms,
    )
    try:
        await apply_database_role_grants(
            engine,
            runtime_role=settings.database_runtime_role,
            identity_provisioner_role=(
                settings.database_identity_provisioner_role
            ),
            backup_role=settings.database_backup_role,
        )
    finally:
        await engine.dispose()


def main() -> int:
    settings = DatabaseMigrationSettings()
    project_root = Path(__file__).resolve().parents[1]
    alembic_config = Config(str(project_root / "alembic.ini"))
    try:
        command.upgrade(alembic_config, "head")
        asyncio.run(apply_grants(settings))
    except Exception as exc:  # noqa: BLE001
        print(f"DATABASE_MIGRATION_FAILED type={type(exc).__name__}")
        return 1
    print("DATABASE_MIGRATION_AND_GRANTS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
