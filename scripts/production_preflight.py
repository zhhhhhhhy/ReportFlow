#!/usr/bin/env python3
"""Validate production configuration and dependencies before traffic is enabled."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from reportflow.auth import TokenAuthenticator
from reportflow.config import Settings
from reportflow.db import (
    EXPECTED_SCHEMA_REVISION,
    count_raw_idempotency_keys,
    ping_database,
    verify_runtime_database_privileges,
    verify_schema_revision,
)
from reportflow.renderer import probe_pdf_converter
from reportflow.runtime import ProductionRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str = ""


def check_pdf_converter(settings: Settings) -> CheckResult:
    if not settings.pdf_conversion_enabled:
        return CheckResult("pdf_converter", "skipped", "disabled")
    try:
        probe_pdf_converter(settings.pdf_converter_path)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("pdf_converter", "failed", type(exc).__name__)
    return CheckResult("pdf_converter", "passed")


def check_oidc_jwks(settings: Settings) -> CheckResult:
    if not (
        settings.oidc_issuer
        and settings.oidc_audience
        and settings.oidc_jwks_url
    ):
        return CheckResult("oidc_jwks", "skipped", "not configured")
    try:
        TokenAuthenticator(settings).verify_jwks()
    except Exception as exc:  # noqa: BLE001
        return CheckResult("oidc_jwks", "failed", type(exc).__name__)
    return CheckResult("oidc_jwks", "passed")


async def run_preflight(
    settings: Settings,
    *,
    require_production: bool = False,
    require_schema: bool | None = None,
    runtime: Any | None = None,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    environment = settings.environment.strip().lower()
    if require_production and environment != "production":
        results.append(CheckResult("configuration", "failed", "environment is not production"))
        return results
    results.append(CheckResult("configuration", "passed", environment))
    results.append(await asyncio.to_thread(check_pdf_converter, settings))
    results.append(await asyncio.to_thread(check_oidc_jwks, settings))
    schema_required = environment == "production" if require_schema is None else require_schema
    owned_runtime = runtime is None
    if runtime is None:
        try:
            runtime = ProductionRuntime.create(settings)
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult("runtime", "failed", type(exc).__name__))
            return results
    try:
        try:
            await ping_database(runtime.engine)
            results.append(CheckResult("database", "passed"))
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult("database", "failed", type(exc).__name__))

        if schema_required:
            try:
                await verify_schema_revision(runtime.engine)
                results.append(CheckResult("schema", "passed", EXPECTED_SCHEMA_REVISION))
            except Exception as exc:  # noqa: BLE001
                results.append(CheckResult("schema", "failed", type(exc).__name__))
        else:
            results.append(CheckResult("schema", "skipped", "not required for this environment"))

        if environment == "production":
            try:
                await verify_runtime_database_privileges(runtime.engine)
                results.append(CheckResult("database_privileges", "passed"))
            except Exception as exc:  # noqa: BLE001
                results.append(
                    CheckResult("database_privileges", "failed", type(exc).__name__)
                )
        else:
            results.append(
                CheckResult("database_privileges", "skipped", "production only")
            )

        if settings.idempotency_key_storage_mode.strip().lower() != "dual":
            results.append(
                CheckResult(
                    "idempotency_dual_write_window",
                    "skipped",
                    "digest mode",
                )
            )
        else:
            deadline = settings.idempotency_dual_write_expires_at
            if (
                deadline is not None
                and deadline.tzinfo is not None
                and deadline.utcoffset() is not None
                and deadline.astimezone(timezone.utc) > datetime.now(timezone.utc)
            ):
                results.append(
                    CheckResult(
                        "idempotency_dual_write_window",
                        "passed",
                        "time bounded",
                    )
                )
            else:
                results.append(
                    CheckResult(
                        "idempotency_dual_write_window",
                        "failed",
                        "expired",
                    )
                )

        if environment != "production":
            results.append(
                CheckResult("idempotency_raw_keys", "skipped", "production only")
            )
        elif settings.idempotency_key_storage_mode.strip().lower() == "dual":
            results.append(
                CheckResult(
                    "idempotency_raw_keys",
                    "skipped",
                    "approved dual-write migration window",
                )
            )
        else:
            try:
                raw_key_count = await count_raw_idempotency_keys(runtime.engine)
                if raw_key_count:
                    results.append(
                        CheckResult(
                            "idempotency_raw_keys",
                            "failed",
                            "legacy rows present",
                        )
                    )
                else:
                    results.append(CheckResult("idempotency_raw_keys", "passed"))
            except Exception as exc:  # noqa: BLE001
                results.append(
                    CheckResult(
                        "idempotency_raw_keys",
                        "failed",
                        type(exc).__name__,
                    )
                )

        try:
            await runtime.queue.redis.ping()
            results.append(CheckResult("redis", "passed"))
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult("redis", "failed", type(exc).__name__))

        try:
            await asyncio.to_thread(runtime.object_store.ping)
            results.append(CheckResult("object_store", "passed"))
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult("object_store", "failed", type(exc).__name__))

        if settings.s3_server_side_encryption:
            try:
                await asyncio.to_thread(runtime.object_store.verify_encryption)
                results.append(CheckResult("object_store_encryption", "passed"))
            except Exception as exc:  # noqa: BLE001
                results.append(
                    CheckResult(
                        "object_store_encryption",
                        "failed",
                        type(exc).__name__,
                    )
                )
        else:
            results.append(
                CheckResult("object_store_encryption", "skipped", "disabled")
            )

        if settings.s3_require_versioning:
            try:
                await asyncio.to_thread(runtime.object_store.verify_versioning)
                results.append(CheckResult("object_store_versioning", "passed"))
            except Exception as exc:  # noqa: BLE001
                results.append(
                    CheckResult(
                        "object_store_versioning",
                        "failed",
                        type(exc).__name__,
                    )
                )
        else:
            results.append(
                CheckResult("object_store_versioning", "skipped", "disabled")
            )
    finally:
        if owned_runtime:
            try:
                await runtime.close()
            except Exception as exc:  # noqa: BLE001
                results.append(CheckResult("runtime_close", "failed", type(exc).__name__))
    return results


def _print_results(results: list[CheckResult], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(item) for item in results], ensure_ascii=False))
        return
    for item in results:
        suffix = f" ({item.detail})" if item.detail else ""
        print(f"PREFLIGHT_{item.status.upper()} {item.name}{suffix}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-production",
        action="store_true",
        help="fail unless REPORTFLOW_ENVIRONMENT=production",
    )
    parser.add_argument(
        "--require-schema",
        action="store_true",
        help="check the current Alembic head even outside production",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable results")
    args = parser.parse_args()
    try:
        settings = Settings()
        results = asyncio.run(
            run_preflight(
                settings,
                require_production=args.require_production,
                require_schema=True if args.require_schema else None,
            )
        )
    except Exception as exc:  # noqa: BLE001
        results = [CheckResult("configuration", "failed", type(exc).__name__)]
    _print_results(results, args.json)
    return 0 if results and all(item.status in {"passed", "skipped"} for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
