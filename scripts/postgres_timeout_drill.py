#!/usr/bin/env python3
"""Verify PostgreSQL timeout and connection-recovery behavior in staging."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from reportflow.config import Settings
from reportflow.db import create_engine_and_session


class TimeoutDrillError(RuntimeError):
    pass


@dataclass(frozen=True)
class DrillResult:
    name: str
    status: str
    detail: str = ""


def validate_target(settings: Settings) -> None:
    if settings.environment.strip().lower() != "staging":
        raise TimeoutDrillError("超时演练只允许在 staging 环境运行")
    url = make_url(settings.database_url)
    if url.drivername != "postgresql+asyncpg" or url.query.get("ssl") != "verify-full":
        raise TimeoutDrillError("超时演练要求 PostgreSQL asyncpg 和 ssl=verify-full")


def _sqlstate(exc: BaseException) -> str | None:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        state = getattr(current, "sqlstate", None)
        if isinstance(state, str):
            return state
        current = getattr(current, "orig", None) or getattr(current, "__cause__", None)
    return None


async def _read_timeout_ms(connection, setting: str) -> int:
    value = await connection.scalar(
        text(
            "SELECT EXTRACT(EPOCH FROM "
            f"current_setting('{setting}')::interval) * 1000"
        )
    )
    return int(Decimal(value))


async def _verify_server_settings(engine: AsyncEngine, settings: Settings) -> None:
    async with engine.connect() as connection:
        actual = {
            "statement_timeout": await _read_timeout_ms(connection, "statement_timeout"),
            "lock_timeout": await _read_timeout_ms(connection, "lock_timeout"),
            "idle_in_transaction_session_timeout": await _read_timeout_ms(
                connection, "idle_in_transaction_session_timeout"
            ),
        }
        application_name = await connection.scalar(text("SELECT current_setting('application_name')"))
    expected = {
        "statement_timeout": settings.database_statement_timeout_ms,
        "lock_timeout": settings.database_lock_timeout_ms,
        "idle_in_transaction_session_timeout": settings.database_idle_transaction_timeout_ms,
    }
    if actual != expected or application_name != "reportflow":
        raise TimeoutDrillError("PostgreSQL 服务端连接参数与应用配置不一致")


async def _probe_statement_timeout(engine: AsyncEngine, probe_timeout_ms: int) -> None:
    async with engine.connect() as connection:
        transaction = await connection.begin()
        cancelled = False
        try:
            await connection.execute(
                text("SELECT set_config('statement_timeout', :timeout, true)"),
                {"timeout": f"{probe_timeout_ms}ms"},
            )
            try:
                await asyncio.wait_for(
                    connection.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": 5}),
                    timeout=5.0,
                )
            except DBAPIError as exc:
                if _sqlstate(exc) != "57014":
                    raise TimeoutDrillError("语句取消返回了非预期 SQLSTATE") from exc
                cancelled = True
        finally:
            await transaction.rollback()
        if not cancelled:
            raise TimeoutDrillError("statement_timeout 未取消超时语句")
        await connection.execute(text("SELECT 1"))


async def _probe_lock_timeout(engine: AsyncEngine, probe_timeout_ms: int) -> None:
    lock_id = secrets.randbits(62)
    async with engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(:lock_id)"), {"lock_id": lock_id})
        try:
            async with engine.connect() as waiter:
                transaction = await waiter.begin()
                cancelled = False
                try:
                    await waiter.execute(
                        text("SELECT set_config('lock_timeout', :timeout, true)"),
                        {"timeout": f"{probe_timeout_ms}ms"},
                    )
                    try:
                        await asyncio.wait_for(
                            waiter.execute(
                                text("SELECT pg_advisory_lock(:lock_id)"),
                                {"lock_id": lock_id},
                            ),
                            timeout=5.0,
                        )
                    except DBAPIError as exc:
                        if _sqlstate(exc) not in {"55P03", "57014"}:
                            raise TimeoutDrillError("锁等待取消返回了非预期 SQLSTATE") from exc
                        cancelled = True
                finally:
                    await transaction.rollback()
                if not cancelled:
                    raise TimeoutDrillError("lock_timeout 未取消锁等待")
                await waiter.execute(text("SELECT 1"))
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id})


async def run_timeout_drill(
    settings: Settings,
    *,
    probe_timeout_ms: int = 250,
    engine: AsyncEngine | None = None,
) -> list[DrillResult]:
    if not 100 <= probe_timeout_ms <= 2_000:
        return [DrillResult("configuration", "failed", "probe timeout out of range")]
    try:
        validate_target(settings)
    except Exception as exc:  # noqa: BLE001
        return [DrillResult("target", "failed", type(exc).__name__)]

    results = [DrillResult("target", "passed")]
    owned_engine = engine is None
    if engine is None:
        try:
            engine, _ = create_engine_and_session(
                settings.database_url,
                pool_size=max(2, settings.database_pool_size),
                max_overflow=settings.database_max_overflow,
                pool_timeout=settings.database_pool_timeout_seconds,
                pool_recycle=settings.database_pool_recycle_seconds,
                connect_timeout=settings.database_connect_timeout_seconds,
                statement_timeout_ms=settings.database_statement_timeout_ms,
                lock_timeout_ms=settings.database_lock_timeout_ms,
                idle_transaction_timeout_ms=settings.database_idle_transaction_timeout_ms,
            )
        except Exception as exc:  # noqa: BLE001
            results.append(DrillResult("engine", "failed", type(exc).__name__))
            return results

    checks: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
        ("server_settings", lambda: _verify_server_settings(engine, settings)),
        ("statement_timeout", lambda: _probe_statement_timeout(engine, probe_timeout_ms)),
        ("lock_timeout", lambda: _probe_lock_timeout(engine, probe_timeout_ms)),
    )
    try:
        for name, check in checks:
            try:
                await check()
                results.append(DrillResult(name, "passed"))
            except Exception as exc:  # noqa: BLE001
                results.append(DrillResult(name, "failed", type(exc).__name__))
    finally:
        if owned_engine:
            try:
                await engine.dispose()
            except Exception as exc:  # noqa: BLE001
                results.append(DrillResult("engine_close", "failed", type(exc).__name__))
    return results


def _print_results(results: list[DrillResult], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(item) for item in results], ensure_ascii=False))
        return
    for item in results:
        suffix = f" ({item.detail})" if item.detail else ""
        print(f"POSTGRES_TIMEOUT_{item.status.upper()} {item.name}{suffix}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-timeout-ms", type=int, default=250)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        results = asyncio.run(
            run_timeout_drill(Settings(), probe_timeout_ms=args.probe_timeout_ms)
        )
    except Exception as exc:  # noqa: BLE001
        results = [DrillResult("configuration", "failed", type(exc).__name__)]
    _print_results(results, args.json)
    return 0 if results and all(item.status == "passed" for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
