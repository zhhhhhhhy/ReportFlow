from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from reportflow.config import Settings
from scripts import production_preflight


class _FakeRedis:
    async def ping(self):
        return True


class _FakeStore:
    def ping(self):
        return None


def test_preflight_checks_dependencies_without_printing_connection_details(monkeypatch):
    async def fake_ping_database(engine):
        return None

    monkeypatch.setattr(production_preflight, "ping_database", fake_ping_database)
    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=_FakeStore(),
    )
    results = asyncio.run(
        production_preflight.run_preflight(
            Settings(REPORTFLOW_ENVIRONMENT="development", _env_file=None),
            runtime=runtime,
        )
    )
    assert [(item.name, item.status) for item in results] == [
        ("configuration", "passed"),
        ("pdf_converter", "skipped"),
        ("oidc_jwks", "skipped"),
        ("database", "passed"),
        ("schema", "skipped"),
        ("database_privileges", "skipped"),
        ("idempotency_dual_write_window", "skipped"),
        ("idempotency_raw_keys", "skipped"),
        ("redis", "passed"),
        ("object_store", "passed"),
        ("object_store_encryption", "skipped"),
        ("object_store_versioning", "skipped"),
    ]


def test_preflight_require_production_fails_before_dependency_access():
    results = asyncio.run(
        production_preflight.run_preflight(
            Settings(REPORTFLOW_ENVIRONMENT="development", _env_file=None),
            require_production=True,
        )
    )
    assert results == [
        production_preflight.CheckResult("configuration", "failed", "environment is not production")
    ]




def test_preflight_checks_configured_oidc_jwks(monkeypatch):
    calls = []

    class FakeAuthenticator:
        def __init__(self, settings):
            calls.append(settings.oidc_jwks_url)

        def verify_jwks(self):
            calls.append("verify")

    monkeypatch.setattr(production_preflight, "TokenAuthenticator", FakeAuthenticator)
    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )

    assert production_preflight.check_oidc_jwks(settings) == (
        production_preflight.CheckResult("oidc_jwks", "passed")
    )
    assert calls == ["https://issuer.example/jwks", "verify"]


def test_preflight_redacts_oidc_jwks_failure(monkeypatch):
    class FailingAuthenticator:
        def __init__(self, settings):
            self.settings = settings

        def verify_jwks(self):
            raise RuntimeError("https://issuer.example/jwks?secret=value")

    monkeypatch.setattr(
        production_preflight,
        "TokenAuthenticator",
        FailingAuthenticator,
    )
    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )

    assert production_preflight.check_oidc_jwks(settings) == (
        production_preflight.CheckResult("oidc_jwks", "failed", "RuntimeError")
    )

def test_preflight_checks_enabled_pdf_converter(monkeypatch, tmp_path):
    converter = tmp_path / "soffice"
    converter.write_text("placeholder", encoding="utf-8")
    converter.chmod(0o700)
    calls = []

    def fake_probe(path):
        calls.append(path)

    monkeypatch.setattr(production_preflight, "probe_pdf_converter", fake_probe)
    settings = Settings(
        REPORTFLOW_ENVIRONMENT="development",
        REPORTFLOW_PDF_CONVERSION_ENABLED=True,
        REPORTFLOW_PDF_CONVERTER_PATH=converter,
        _env_file=None,
    )
    assert production_preflight.check_pdf_converter(settings) == (
        production_preflight.CheckResult("pdf_converter", "passed")
    )
    assert calls == [converter]


def test_preflight_rejects_missing_pdf_converter(tmp_path):
    settings = Settings(
        REPORTFLOW_ENVIRONMENT="development",
        REPORTFLOW_PDF_CONVERSION_ENABLED=True,
        REPORTFLOW_PDF_CONVERTER_PATH=tmp_path / "missing-soffice",
        _env_file=None,
    )
    result = production_preflight.check_pdf_converter(settings)
    assert result.name == "pdf_converter"
    assert result.status == "failed"
    assert "missing-soffice" not in result.detail



def test_preflight_verifies_configured_object_store_encryption(monkeypatch):
    calls = []

    class EncryptedStore(_FakeStore):
        def verify_encryption(self):
            calls.append("verify_encryption")

    async def fake_ping_database(engine):
        return None

    monkeypatch.setattr(production_preflight, "ping_database", fake_ping_database)
    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=EncryptedStore(),
    )
    results = asyncio.run(
        production_preflight.run_preflight(
            Settings(
                REPORTFLOW_ENVIRONMENT="development",
                REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="AES256",
                _env_file=None,
            ),
            runtime=runtime,
        )
    )
    assert calls == ["verify_encryption"]
    assert production_preflight.CheckResult(
        "object_store_encryption",
        "passed",
    ) in results



def test_preflight_rejects_disabled_bucket_versioning(monkeypatch):
    class VersioningStore(_FakeStore):
        def verify_versioning(self):
            raise RuntimeError("versioning disabled")

    async def fake_ping_database(engine):
        return None

    monkeypatch.setattr(production_preflight, "ping_database", fake_ping_database)
    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=VersioningStore(),
    )
    results = asyncio.run(
        production_preflight.run_preflight(
            Settings(REPORTFLOW_S3_REQUIRE_VERSIONING=True, _env_file=None),
            runtime=runtime,
        )
    )
    assert production_preflight.CheckResult(
        "object_store_versioning",
        "failed",
        "RuntimeError",
    ) in results



def test_production_preflight_enforces_runtime_database_privileges(monkeypatch):
    calls = []

    async def fake_ping_database(engine):
        calls.append("database")

    async def fake_verify_schema_revision(engine):
        calls.append("schema")

    async def fake_verify_runtime_database_privileges(engine):
        calls.append("database_privileges")
        raise RuntimeError("credential details must not be printed")

    async def fake_count_raw_idempotency_keys(engine):
        calls.append("idempotency_raw_keys")
        return 0

    monkeypatch.setattr(production_preflight, "ping_database", fake_ping_database)
    monkeypatch.setattr(
        production_preflight,
        "verify_schema_revision",
        fake_verify_schema_revision,
    )
    monkeypatch.setattr(
        production_preflight,
        "verify_runtime_database_privileges",
        fake_verify_runtime_database_privileges,
    )
    monkeypatch.setattr(
        production_preflight,
        "count_raw_idempotency_keys",
        fake_count_raw_idempotency_keys,
    )
    monkeypatch.setattr(
        production_preflight,
        "check_oidc_jwks",
        lambda settings: production_preflight.CheckResult("oidc_jwks", "passed"),
    )

    class ProductionStore(_FakeStore):
        def verify_encryption(self):
            return None

        def verify_versioning(self):
            return None

    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=ProductionStore(),
    )
    settings = Settings(
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_DATABASE_URL=(
            "postgresql+asyncpg://runtime:secret@db.example/reportflow"
            "?ssl=verify-full"
        ),
        REPORTFLOW_REDIS_URL="rediss://redis.example:6380/0",
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="AES256",
        REPORTFLOW_S3_REQUIRE_VERSIONING=True,
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )
    results = asyncio.run(
        production_preflight.run_preflight(settings, runtime=runtime)
    )

    assert calls == [
        "database",
        "schema",
        "database_privileges",
        "idempotency_raw_keys",
    ]
    assert production_preflight.CheckResult(
        "database_privileges", "failed", "RuntimeError"
    ) in results
    assert all("credential" not in item.detail for item in results)
    assert production_preflight.CheckResult(
        "idempotency_raw_keys", "passed"
    ) in results


def test_production_preflight_rejects_raw_idempotency_key_residue(monkeypatch):
    async def no_op(_engine):
        return None

    async def raw_rows(_engine):
        return 3

    monkeypatch.setattr(production_preflight, "ping_database", no_op)
    monkeypatch.setattr(production_preflight, "verify_schema_revision", no_op)
    monkeypatch.setattr(
        production_preflight,
        "verify_runtime_database_privileges",
        no_op,
    )
    monkeypatch.setattr(production_preflight, "count_raw_idempotency_keys", raw_rows)
    monkeypatch.setattr(
        production_preflight,
        "check_oidc_jwks",
        lambda _settings: production_preflight.CheckResult("oidc_jwks", "passed"),
    )

    class ProductionStore(_FakeStore):
        def verify_encryption(self):
            return None

        def verify_versioning(self):
            return None

    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=ProductionStore(),
    )
    settings = Settings(
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_DATABASE_URL=(
            "postgresql+asyncpg://runtime:secret@db.example/reportflow"
            "?ssl=verify-full"
        ),
        REPORTFLOW_REDIS_URL="rediss://redis.example:6380/0",
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="AES256",
        REPORTFLOW_S3_REQUIRE_VERSIONING=True,
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )

    results = asyncio.run(
        production_preflight.run_preflight(settings, runtime=runtime)
    )

    assert production_preflight.CheckResult(
        "idempotency_raw_keys", "failed", "legacy rows present"
    ) in results
    assert all("3" not in item.detail for item in results)


def test_preflight_rechecks_dual_write_deadline_after_settings_load(monkeypatch):
    async def fake_ping_database(_engine):
        return None

    monkeypatch.setattr(production_preflight, "ping_database", fake_ping_database)
    runtime = SimpleNamespace(
        engine=object(),
        queue=SimpleNamespace(redis=_FakeRedis()),
        object_store=_FakeStore(),
    )
    settings = Settings(
        REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE="dual",
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=True,
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID="CHG-20260811-002",
        REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT=(
            datetime.now(timezone.utc) + timedelta(hours=1)
        ),
        _env_file=None,
    )

    active = asyncio.run(
        production_preflight.run_preflight(settings, runtime=runtime)
    )
    assert production_preflight.CheckResult(
        "idempotency_dual_write_window", "passed", "time bounded"
    ) in active

    settings.idempotency_dual_write_expires_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    expired = asyncio.run(
        production_preflight.run_preflight(settings, runtime=runtime)
    )
    assert production_preflight.CheckResult(
        "idempotency_dual_write_window", "failed", "expired"
    ) in expired
