from __future__ import annotations

import asyncio

import pytest

from reportflow.config import Settings
from scripts.postgres_timeout_drill import (
    DrillResult,
    TimeoutDrillError,
    _sqlstate,
    run_timeout_drill,
    validate_target,
)


def _settings(**overrides) -> Settings:
    values = {
        "REPORTFLOW_ENVIRONMENT": "staging",
        "REPORTFLOW_DATABASE_URL": (
            "postgresql+asyncpg://reportflow:secret@db.example:5432/reportflow"
            "?ssl=verify-full"
        ),
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def test_timeout_drill_rejects_non_staging_and_insecure_targets():
    validate_target(_settings())
    with pytest.raises(TimeoutDrillError, match="staging"):
        validate_target(_settings(REPORTFLOW_ENVIRONMENT="development"))
    with pytest.raises(TimeoutDrillError, match="ssl=verify-full"):
        validate_target(
            _settings(
                REPORTFLOW_DATABASE_URL=(
                    "postgresql+asyncpg://reportflow:secret@db.example:5432/reportflow"
                )
            )
        )


def test_timeout_drill_rejects_unbounded_probe_without_dependency_access():
    results = asyncio.run(run_timeout_drill(_settings(), probe_timeout_ms=99))
    assert results == [
        DrillResult("configuration", "failed", "probe timeout out of range")
    ]


def test_timeout_drill_extracts_nested_sqlstate_without_exposing_error_text():
    inner = RuntimeError("sensitive database detail")
    inner.sqlstate = "57014"
    outer = RuntimeError("wrapper")
    outer.orig = inner
    assert _sqlstate(outer) == "57014"
