from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import httpx
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from reportflow.auth import AuthError, AuthUnavailable, Principal, TokenAuthenticator
from reportflow.llm_refiner import OpenAICompatibleRefiner
from reportflow.models import FieldSuggestion, SuggestionTarget
from reportflow.config import Settings
from reportflow.production_api import _refiner
from reportflow.production_service import ProductionTemplateService
from reportflow.production_api import create_production_app
from reportflow.db import (
    EXPECTED_SCHEMA_REVISION,
    SecurityEvent,
    create_engine_and_session,
    postgresql_connect_args,
    verify_schema_revision,
)


PRODUCTION_CONNECTIONS = {
    "REPORTFLOW_DATABASE_URL": (
        "postgresql+asyncpg://reportflow:secret@db.example:5432/reportflow"
        "?ssl=verify-full"
    ),
    "REPORTFLOW_REDIS_URL": "rediss://redis.example:6380/0",
    "REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION": "AES256",
    "REPORTFLOW_S3_REQUIRE_VERSIONING": True,
}


def test_database_tls_url_uses_asyncpg_supported_ssl_keyword():
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
    from sqlalchemy.engine import make_url

    _args, kwargs = PGDialect_asyncpg().create_connect_args(
        make_url(PRODUCTION_CONNECTIONS["REPORTFLOW_DATABASE_URL"])
    )

    assert kwargs["ssl"] == "verify-full"
    assert "sslmode" not in kwargs


def test_postgresql_connections_set_bounded_server_timeouts():
    connect_args = postgresql_connect_args(
        connect_timeout=7.5,
        statement_timeout_ms=30_000,
        lock_timeout_ms=5_000,
        idle_transaction_timeout_ms=20_000,
    )

    assert connect_args == {
        "timeout": 7.5,
        "server_settings": {
            "statement_timeout": "30000",
            "lock_timeout": "5000",
            "idle_in_transaction_session_timeout": "20000",
            "application_name": "reportflow",
        },
    }
    with pytest.raises(ValueError, match="lock timeout"):
        postgresql_connect_args(
            connect_timeout=1.0,
            statement_timeout_ms=1_000,
            lock_timeout_ms=1_001,
            idle_transaction_timeout_ms=1_000,
        )


def test_alembic_has_one_head_matching_application_schema_revision():
    project_root = Path(__file__).resolve().parents[1]
    config = Config(str(project_root / "alembic.ini"))
    heads = ScriptDirectory.from_config(config).get_heads()

    assert heads == [EXPECTED_SCHEMA_REVISION]


def test_production_schema_readiness_requires_exact_alembic_head():
    async def scenario() -> None:
        engine, _session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            await connection.execute(
                text("INSERT INTO alembic_version(version_num) VALUES (:revision)"),
                {"revision": EXPECTED_SCHEMA_REVISION},
            )
        await verify_schema_revision(engine)
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE alembic_version SET version_num = '0008_job_leases'"))
        with pytest.raises(RuntimeError, match="不匹配"):
            await verify_schema_revision(engine)
        await engine.dispose()

    asyncio.run(scenario())


def test_auth_requires_oidc_when_dev_mode_is_disabled():
    authenticator = TokenAuthenticator(
        Settings(REPORTFLOW_ENVIRONMENT="development", REPORTFLOW_DEV_AUTH_ENABLED=False, _env_file=None)
    )

    with pytest.raises(AuthError):
        authenticator.authenticate(None, "tenant-a")


def test_settings_reject_unknown_environment_and_insecure_oidc():
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        Settings(REPORTFLOW_LOG_LEVEL="TRACE", _env_file=None)

    with pytest.raises(ValueError, match="必须是 development"):
        Settings(REPORTFLOW_ENVIRONMENT="prod", _env_file=None)

    with pytest.raises(ValueError, match="liveness 和 readiness"):
        Settings(
            REPORTFLOW_WORKER_HEARTBEAT_FILE="/tmp/same-worker-marker",
            REPORTFLOW_WORKER_READINESS_FILE="/tmp/same-worker-marker",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="落盘预算"):
        Settings(
            REPORTFLOW_MAX_ARTIFACT_BYTES=64 * 1024 * 1024,
            REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS=2,
            REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES=64 * 1024 * 1024,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="source 限流"):
        Settings(
            REPORTFLOW_RATE_LIMIT_REQUESTS=10,
            REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS=9,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="lock timeout"):
        Settings(
            REPORTFLOW_DATABASE_STATEMENT_TIMEOUT_MS=5_000,
            REPORTFLOW_DATABASE_LOCK_TIMEOUT_MS=6_000,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="三次 heartbeat"):
        Settings(
            REPORTFLOW_JOB_STALE_SECONDS=60,
            REPORTFLOW_JOB_LEASE_HEARTBEAT_SECONDS=21,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="图片总预算"):
        Settings(
            REPORTFLOW_MAX_IMAGE_ASSET_BYTES=10 * 1024 * 1024,
            REPORTFLOW_MAX_GENERATION_IMAGE_BYTES_PER_JOB=1024 * 1024,
            _env_file=None,
        )

    with pytest.raises(ValueError, match="必须使用 HTTPS"):
        Settings(
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="http://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
            _env_file=None,
        )


def test_production_settings_fail_closed_for_incomplete_runtime():
    with pytest.raises(ValueError, match="必须使用 PostgreSQL"):
        Settings(
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_DATABASE_URL="sqlite+aiosqlite:///:memory:",
            _env_file=None,
        )

    with pytest.raises(ValueError, match="必须配置 S3/MinIO"):
        Settings(
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            _env_file=None,
        )


def test_production_external_endpoints_require_https():
    common = {
        "REPORTFLOW_ENVIRONMENT": "production",
        "REPORTFLOW_OIDC_ISSUER": "https://issuer.example",
        "REPORTFLOW_OIDC_AUDIENCE": "reportflow",
        "REPORTFLOW_OIDC_JWKS_URL": "https://issuer.example/jwks",
        "REPORTFLOW_S3_ENDPOINT_URL": "https://s3.example",
        "_env_file": None,
    }
    with pytest.raises(ValueError, match="DeepSeek endpoint"):
        Settings(**common, DEEPSEEK_BASE_URL="http://llm.example")
    invalid_s3 = {**common, "REPORTFLOW_S3_ENDPOINT_URL": "http://s3.example"}
    with pytest.raises(ValueError, match="S3 endpoint"):
        Settings(**invalid_s3)
    with pytest.raises(ValueError, match="ssl=verify-full"):
        Settings(
            **common,
            REPORTFLOW_DATABASE_URL=(
                "postgresql+asyncpg://reportflow:secret@db.example/reportflow"
            ),
        )
    with pytest.raises(ValueError, match="ssl=verify-full"):
        Settings(
            **common,
            REPORTFLOW_DATABASE_URL=(
                "postgresql+asyncpg://reportflow:secret@db.example/reportflow"
                "?ssl=require"
            ),
        )
    with pytest.raises(ValueError, match="rediss"):
        Settings(
            **common,
            REPORTFLOW_DATABASE_URL=PRODUCTION_CONNECTIONS["REPORTFLOW_DATABASE_URL"],
            REPORTFLOW_REDIS_URL="redis://redis.example:6379/0",
        )
    settings = Settings(**common, **PRODUCTION_CONNECTIONS)
    assert settings.redis_url.startswith("rediss://")
    with pytest.raises(ValueError, match="禁止通过 URL 覆盖"):
        Settings(
            **common,
            REPORTFLOW_DATABASE_URL=PRODUCTION_CONNECTIONS["REPORTFLOW_DATABASE_URL"],
            REPORTFLOW_REDIS_URL=(
                "rediss://redis.example:6380/0?ssl_cert_reqs=none"
            ),
        )


def test_production_rejects_identity_auto_provision():
    with pytest.raises(ValueError, match="禁止自动创建租户"):
        Settings(
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
            REPORTFLOW_IDENTITY_AUTO_PROVISION=True,
            _env_file=None,
        )



def test_download_temp_dir_cleanup_is_scoped_and_rejects_symlink(tmp_path):
    from reportflow.production_api import _prepare_download_temp_dir

    download_root = tmp_path / "downloads"
    download_root.mkdir()
    stale = download_root / "reportflow-artifact-stale.part"
    keep = download_root / "operator-note.txt"
    stale.write_bytes(b"stale")
    keep.write_text("keep", encoding="utf-8")

    _prepare_download_temp_dir(download_root)

    assert not stale.exists()
    assert keep.read_text(encoding="utf-8") == "keep"

    target = tmp_path / "real-downloads"
    target.mkdir()
    symlink = tmp_path / "download-link"
    symlink.symlink_to(target, target_is_directory=True)
    with pytest.raises(RuntimeError, match="符号链接"):
        _prepare_download_temp_dir(symlink)

def test_production_requires_separate_api_metrics_server():
    common = {
        **PRODUCTION_CONNECTIONS,
        "REPORTFLOW_ENVIRONMENT": "production",
        "REPORTFLOW_OIDC_ISSUER": "https://issuer.example",
        "REPORTFLOW_OIDC_AUDIENCE": "reportflow",
        "REPORTFLOW_OIDC_JWKS_URL": "https://issuer.example/jwks",
        "REPORTFLOW_S3_ENDPOINT_URL": "https://s3.example",
        "_env_file": None,
    }
    with pytest.raises(ValueError, match="必须启用独立 API 指标端口"):
        Settings(**common, REPORTFLOW_API_METRICS_ENABLED=False)
    with pytest.raises(ValueError, match="JSON 结构化日志"):
        Settings(**common, REPORTFLOW_LOG_JSON=False)
    with pytest.raises(ValueError, match="临时目录必须是绝对路径"):
        Settings(**common, REPORTFLOW_ARTIFACT_DOWNLOAD_TEMP_DIR="relative-downloads")

    app = create_production_app(Settings(**common))
    assert "/metrics" not in {route.path for route in app.routes}


def test_production_metrics_server_lifecycle_is_bounded(monkeypatch):
    import reportflow.production_api as production_api

    events: list[object] = []

    class FakeRuntime:
        async def close(self):
            events.append("runtime.close")

    class FakeMetricsServer:
        def close(self):
            events.append("server.close")

    def fake_start_metrics_http_server(port, host):
        events.append(("server.start", host, port))
        return FakeMetricsServer()

    monkeypatch.setattr(
        production_api.ProductionRuntime,
        "create",
        lambda settings: FakeRuntime(),
    )
    monkeypatch.setattr(
        production_api,
        "start_metrics_http_server",
        fake_start_metrics_http_server,
    )
    settings = Settings(
        **PRODUCTION_CONNECTIONS,
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        REPORTFLOW_API_METRICS_HOST="127.0.0.1",
        REPORTFLOW_API_METRICS_PORT=19091,
        _env_file=None,
    )
    app = create_production_app(settings)

    async def scenario() -> None:
        async with app.router.lifespan_context(app):
            assert app.state.runtime.__class__ is FakeRuntime

    asyncio.run(scenario())

    assert events == [
        ("server.start", "127.0.0.1", 19091),
        "server.close",
        "runtime.close",
    ]


def test_metrics_http_server_close_is_idempotent_and_exhaustive():
    from reportflow.metrics import MetricsHttpServer

    events: list[object] = []

    class FakeServer:
        def shutdown(self):
            events.append("server.shutdown")
            raise OSError("shutdown failed")

        def server_close(self):
            events.append("server.close")

    class FakeThread:
        def join(self, timeout):
            events.append(("thread.join", timeout))

    handle = MetricsHttpServer(FakeServer(), FakeThread())
    with pytest.raises(RuntimeError, match="metrics server shutdown failed"):
        handle.close()
    handle.close()

    assert events == [
        "server.shutdown",
        "server.close",
        ("thread.join", 5.0),
    ]


def test_worker_closes_metrics_when_runtime_creation_fails(monkeypatch, tmp_path):
    import reportflow.config as config
    import reportflow.generation_worker as generation_worker

    events: list[str] = []
    heartbeat = tmp_path / "worker-heartbeat"
    readiness = tmp_path / "worker-ready"
    heartbeat.touch()
    readiness.touch()
    settings = Settings(
        REPORTFLOW_WORKER_HEARTBEAT_FILE=heartbeat,
        REPORTFLOW_WORKER_READINESS_FILE=readiness,
        _env_file=None,
    )

    class FakeMetricsServer:
        def close(self):
            events.append("metrics.close")

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(
        generation_worker,
        "start_metrics_http_server",
        lambda port, host: FakeMetricsServer(),
    )

    def fail_runtime_create(settings):
        raise RuntimeError("runtime create failed")

    monkeypatch.setattr(generation_worker.ProductionRuntime, "create", fail_runtime_create)

    with pytest.raises(RuntimeError, match="runtime create failed"):
        asyncio.run(generation_worker.run_worker())

    assert events == ["metrics.close"]
    assert not heartbeat.exists()
    assert not readiness.exists()


def test_worker_fails_closed_and_closes_metrics_when_pdf_converter_probe_fails(
    monkeypatch,
    tmp_path,
):
    import reportflow.config as config
    import reportflow.generation_worker as generation_worker

    events = []
    settings = Settings(
        REPORTFLOW_PDF_CONVERSION_ENABLED=True,
        REPORTFLOW_PDF_CONVERTER_PATH=tmp_path / "soffice",
        REPORTFLOW_WORKER_HEARTBEAT_FILE=tmp_path / "worker-heartbeat",
        REPORTFLOW_WORKER_READINESS_FILE=tmp_path / "worker-ready",
        _env_file=None,
    )

    class FakeMetricsServer:
        def close(self):
            events.append("metrics.close")

    def fail_probe(path):
        assert path == settings.pdf_converter_path
        raise RuntimeError("converter unavailable")

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(
        generation_worker,
        "start_metrics_http_server",
        lambda port, host: FakeMetricsServer(),
    )
    monkeypatch.setattr(generation_worker, "probe_pdf_converter", fail_probe)

    def unexpected_runtime_create(current_settings):
        raise AssertionError("runtime must not start")

    monkeypatch.setattr(
        generation_worker.ProductionRuntime,
        "create",
        unexpected_runtime_create,
    )

    with pytest.raises(RuntimeError, match="PDF converter preflight failed"):
        asyncio.run(generation_worker.run_worker())

    assert events == ["metrics.close"]


def test_worker_closes_runtime_and_metrics_when_schema_gate_fails(monkeypatch, tmp_path):
    import reportflow.config as config
    import reportflow.generation_worker as generation_worker

    events: list[str] = []
    settings = Settings(
        REPORTFLOW_WORKER_HEARTBEAT_FILE=tmp_path / "worker-heartbeat",
        REPORTFLOW_WORKER_READINESS_FILE=tmp_path / "worker-ready",
        _env_file=None,
    )

    class FakeMetricsServer:
        def close(self):
            events.append("metrics.close")

    class FakeRuntime:
        async def close(self):
            events.append("runtime.close")

    async def fail_schema(runtime):
        raise RuntimeError("schema gate failed")

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(
        generation_worker,
        "start_metrics_http_server",
        lambda port, host: FakeMetricsServer(),
    )
    monkeypatch.setattr(
        generation_worker.ProductionRuntime,
        "create",
        lambda current_settings: FakeRuntime(),
    )
    monkeypatch.setattr(generation_worker, "verify_worker_schema", fail_schema)

    with pytest.raises(RuntimeError, match="schema gate failed"):
        asyncio.run(generation_worker.run_worker())

    assert events == ["runtime.close", "metrics.close"]



def test_worker_readiness_recovers_after_dependency_failure_and_clears_on_exit(
    monkeypatch,
    tmp_path,
):
    import signal

    import reportflow.config as config
    import reportflow.generation_worker as generation_worker

    heartbeat = tmp_path / "worker-heartbeat"
    readiness = tmp_path / "worker-ready"
    settings = Settings(
        REPORTFLOW_WORKER_HEARTBEAT_FILE=heartbeat,
        REPORTFLOW_WORKER_READINESS_FILE=readiness,
        REPORTFLOW_WORKER_READINESS_CHECK_SECONDS=0.1,
        REPORTFLOW_OUTBOX_POLL_SECONDS=0.1,
        _env_file=None,
    )
    events: list[object] = []
    handlers = {}
    queue_calls = {"depth": 0}

    class FakeMetricsServer:
        def close(self):
            events.append("metrics.close")

    class FakeWorkerReadyGauge:
        def set(self, value):
            events.append(("worker_ready", value))

    class FakeQueue:
        async def depth(self):
            queue_calls["depth"] += 1
            if queue_calls["depth"] == 1:
                raise RuntimeError("redis temporarily unavailable")
            return 0

        async def pending_count(self):
            return 0

        async def dead_letter_depth(self):
            return 0

    class FakeJobs:
        async def operational_metrics(self):
            return {
                "oldest_active_age_seconds": 0,
                "failed_final": 0,
                "outbox_pending": 0,
            }

    class FakeObjectStore:
        def ping(self):
            events.append("object_store.ping")

    class FakeRuntime:
        def __init__(self):
            self.settings = settings
            self.queue = FakeQueue()
            self.jobs = FakeJobs()
            self.object_store = FakeObjectStore()

        async def close(self):
            events.append("runtime.close")

    class FakeDispatcher:
        def __init__(self, runtime):
            pass

        async def run_once(self):
            return 0

    class FakeWorker:
        def __init__(self, queue, handler):
            pass

        async def run_once(self, count, block_ms):
            for _ in range(300):
                if readiness.exists() and queue_calls["depth"] >= 2:
                    handlers[signal.SIGTERM]()
                    await asyncio.sleep(0)
                    return 1
                await asyncio.sleep(0.01)
            raise asyncio.CancelledError()

    original_clear = generation_worker._clear_marker
    original_touch = generation_worker._touch_marker

    def tracked_clear(path):
        if path == readiness:
            events.append(("readiness.clear", queue_calls["depth"]))
        original_clear(path)

    def tracked_touch(path):
        if path == readiness:
            events.append(("readiness.touch", queue_calls["depth"]))
        original_touch(path)

    async def pass_schema(runtime):
        return None

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(
        generation_worker,
        "start_metrics_http_server",
        lambda port, host: FakeMetricsServer(),
    )
    monkeypatch.setattr(
        generation_worker.ProductionRuntime,
        "create",
        lambda current_settings: FakeRuntime(),
    )
    monkeypatch.setattr(generation_worker, "verify_worker_schema", pass_schema)
    monkeypatch.setattr(generation_worker, "OutboxDispatcher", FakeDispatcher)
    monkeypatch.setattr(generation_worker, "RedisStreamWorker", FakeWorker)
    monkeypatch.setattr(generation_worker, "_clear_marker", tracked_clear)
    monkeypatch.setattr(generation_worker, "_touch_marker", tracked_touch)
    monkeypatch.setattr(
        generation_worker,
        "WORKER_DEPENDENCY_READY",
        FakeWorkerReadyGauge(),
    )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(
            loop,
            "add_signal_handler",
            lambda signum, callback: handlers.__setitem__(signum, callback),
        )
        monkeypatch.setattr(
            loop,
            "remove_signal_handler",
            lambda signum: handlers.pop(signum, None) is not None,
        )
        await asyncio.wait_for(generation_worker.run_worker(), timeout=3)

    asyncio.run(scenario())

    assert heartbeat.exists()
    assert not readiness.exists()
    assert ("readiness.clear", 1) in events
    assert any(
        event[0] == "readiness.touch" and event[1] >= 2
        for event in events
        if isinstance(event, tuple)
    )
    readiness_values = [
        event[1]
        for event in events
        if isinstance(event, tuple) and event[0] == "worker_ready"
    ]
    assert 1 in readiness_values
    assert readiness_values[-1] == 0
    assert events[-2:] == ["runtime.close", "metrics.close"]

def test_auth_rejects_oversized_bearer_header_before_oidc_work():
    authenticator = TokenAuthenticator(
        Settings(
            REPORTFLOW_ENVIRONMENT="development",
            REPORTFLOW_MAX_AUTH_HEADER_BYTES=1024,
            _env_file=None,
        )
    )
    with pytest.raises(AuthError, match="过长"):
        authenticator.authenticate("Bearer " + "x" * 2048)


def test_explicit_dev_auth_is_tenant_scoped_and_role_checked():
    authenticator = TokenAuthenticator(
        Settings(REPORTFLOW_ENVIRONMENT="development", REPORTFLOW_DEV_AUTH_ENABLED=True, _env_file=None)
    )
    principal = authenticator.authenticate(None, "tenant-a")

    assert principal.tenant_id == "tenant-a"
    assert principal.has_role("admin")
    assert not Principal("u", "t", ("member",)).has_role("admin")

    with pytest.raises(AuthError):
        authenticator.authenticate(None, "../outside")


def test_oidc_jwt_signature_audience_expiry_and_roles_are_verified():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    settings = Settings(
        **PRODUCTION_CONNECTIONS,
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        _env_file=None,
    )
    authenticator = TokenAuthenticator(settings)

    class FakeSigningKey:
        key = private_key.public_key()
        key_id = "test-key"
        algorithm_name = "RS256"

    class FakeJwksClient:
        def get_signing_keys(self, refresh=False):
            return [FakeSigningKey()]

        @staticmethod
        def match_kid(keys, kid):
            return next((key for key in keys if key.key_id == kid), None)

    authenticator._jwks_client = FakeJwksClient()
    token = jwt.encode(
        {
            "sub": "user-1",
            "tenant_id": "tenant-a",
            "roles": "admin",  # malformed role shape must fail closed
            "iss": settings.oidc_issuer,
            "aud": settings.oidc_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )
    principal = authenticator.authenticate(f"Bearer {token}")
    assert principal.subject == "user-1"
    assert principal.tenant_id == "tenant-a"
    assert principal.roles == ()

    FakeSigningKey.algorithm_name = "RS384"
    with pytest.raises(AuthError, match="signing key 算法"):
        authenticator.authenticate(f"Bearer {token}")
    FakeSigningKey.algorithm_name = "RS256"

    wrong_audience = jwt.encode(
        {
            "sub": "user-1",
            "tenant_id": "tenant-a",
            "iss": settings.oidc_issuer,
            "aud": "wrong-audience",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )
    with pytest.raises(AuthError):
        authenticator.authenticate(f"Bearer {wrong_audience}")

def test_oidc_jwks_client_uses_bounded_cache_refresh_and_timeout(monkeypatch):
    captured = {}

    class FakeSigningKey:
        algorithm_name = "RS256"

    class FakeJwksClient:
        def __init__(self, url, **kwargs):
            captured.update(url=url, kwargs=kwargs, refreshes=[])

        def get_signing_keys(self, refresh=False):
            captured["refreshes"].append(refresh)
            return [FakeSigningKey()]

    import jwt

    monkeypatch.setattr(jwt, "PyJWKClient", FakeJwksClient)
    settings = Settings(
        **PRODUCTION_CONNECTIONS,
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        REPORTFLOW_OIDC_TIMEOUT_SECONDS=7.5,
        REPORTFLOW_OIDC_JWKS_CACHE_SECONDS=420,
        REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS=20,
        REPORTFLOW_OIDC_JWKS_LOCK_TIMEOUT_SECONDS=1.5,
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        _env_file=None,
    )
    TokenAuthenticator(settings).verify_jwks()

    assert captured == {
        "url": "https://issuer.example/jwks",
        "kwargs": {
            "cache_jwk_set": True,
            "cache_keys": False,
            "lifespan": 420.0,
            "timeout": 7.5,
        },
        "refreshes": [True],
    }



def test_oidc_real_jwks_http_fetch_and_token_verification():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(
        private_key.public_key(),
        as_dict=True,
    )
    jwk.update({"kid": "live-key", "use": "sig", "alg": "RS256"})
    payload = json.dumps({"keys": [jwk]}).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/jwks":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = Settings(
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL=f"http://127.0.0.1:{server.server_port}/jwks",
            _env_file=None,
        )
        authenticator = TokenAuthenticator(settings)
        authenticator.verify_jwks()
        token = jwt.encode(
            {
                "sub": "user-1",
                "tenant_id": "tenant-a",
                "iss": settings.oidc_issuer,
                "aud": settings.oidc_audience,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "live-key"},
        )
        principal = authenticator.authenticate(f"Bearer {token}")
        assert principal.subject == "user-1"
        assert principal.tenant_id == "tenant-a"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

def test_oidc_jwks_connection_failure_is_unavailable_and_backed_off():
    import jwt

    class FailingJwksClient:
        def __init__(self):
            self.calls = 0

        def get_signing_keys(self, refresh=False):
            self.calls += 1
            raise jwt.PyJWKClientConnectionError("identity provider unavailable")

    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS=60,
        _env_file=None,
    )
    authenticator = TokenAuthenticator(settings)
    client = FailingJwksClient()
    authenticator._jwks_client = client

    with pytest.raises(AuthUnavailable):
        authenticator.verify_jwks()
    with pytest.raises(AuthUnavailable):
        authenticator.verify_jwks()
    assert client.calls == 1



def test_oidc_malformed_jwks_is_dependency_unavailable():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class MalformedJwksClient:
        def get_signing_keys(self, refresh=False):
            raise jwt.PyJWKSetError("malformed key set")

    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )
    authenticator = TokenAuthenticator(settings)
    authenticator._jwks_client = MalformedJwksClient()
    token = jwt.encode(
        {
            "sub": "user-1",
            "tenant_id": "tenant-a",
            "iss": settings.oidc_issuer,
            "aud": settings.oidc_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )

    with pytest.raises(AuthUnavailable, match="结构无效"):
        authenticator.authenticate(f"Bearer {token}")

def test_oidc_unknown_kid_forced_refresh_is_rate_limited():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class KnownKey:
        key = private_key.public_key()
        key_id = "known-key"
        algorithm_name = "RS256"

    class FakeJwksClient:
        def __init__(self):
            self.refresh_calls = 0

        def get_signing_keys(self, refresh=False):
            if refresh:
                self.refresh_calls += 1
            return [KnownKey()]

        @staticmethod
        def match_kid(keys, kid):
            return next((key for key in keys if key.key_id == kid), None)

    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS=60,
        _env_file=None,
    )
    authenticator = TokenAuthenticator(settings)
    client = FakeJwksClient()
    authenticator._jwks_client = client

    def token(kid):
        return jwt.encode(
            {
                "sub": "user-1",
                "tenant_id": "tenant-a",
                "iss": settings.oidc_issuer,
                "aud": settings.oidc_audience,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            },
            private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    with pytest.raises(AuthError):
        authenticator.authenticate(f"Bearer {token('unknown-1')}")
    with pytest.raises(AuthError):
        authenticator.authenticate(f"Bearer {token('unknown-2')}")
    assert client.refresh_calls == 1


def test_oidc_bounded_settings_reject_unsafe_relationships():
    with pytest.raises(ValueError, match="最小刷新间隔"):
        Settings(
            REPORTFLOW_OIDC_JWKS_CACHE_SECONDS=30,
            REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS=31,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="锁等待上限"):
        Settings(
            REPORTFLOW_OIDC_TIMEOUT_SECONDS=1,
            REPORTFLOW_OIDC_JWKS_LOCK_TIMEOUT_SECONDS=2,
            _env_file=None,
        )

def test_llm_refiner_redacts_document_text_by_default(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        body = b'{"choices":[{"message":{"content":"{\"suggestions\":[]}"}}]}'

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self):
            yield self.body

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method, url, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: FakeClient())
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="敏感公司名称")],
    )

    import asyncio
    import json
    result = asyncio.run(OpenAICompatibleRefiner("https://llm.example", "model", "key").refine([suggestion]))
    assert result == [suggestion]
    prompt = json.loads(captured["json"]["messages"][1]["content"])
    assert prompt["suggestions"][0]["targets"][0]["text"] == ""


def test_llm_refiner_rejects_oversized_prompt_without_network(monkeypatch):
    class NeverCalledClient:
        async def __aenter__(self):
            raise AssertionError("oversized prompt must not call the provider")

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: NeverCalledClient())
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="x" * 4000)],
    )

    import asyncio

    result = asyncio.run(
        OpenAICompatibleRefiner(
            "https://llm.example",
            "model",
            "key",
            send_document_text=True,
            max_prompt_bytes=1024,
        ).refine([suggestion])
    )
    assert result == [suggestion]


def test_llm_refiner_rejects_oversized_response_fail_open(monkeypatch):
    class OversizedResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield b"x" * 2048

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method, url, **kwargs):
            return OversizedResponse()

    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: FakeClient())
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
    )

    import asyncio

    result = asyncio.run(
        OpenAICompatibleRefiner(
            "https://llm.example",
            "model",
            "key",
            max_response_bytes=1024,
        ).refine([suggestion])
    )
    assert result == [suggestion]



def test_llm_partial_response_preserves_order_and_all_rule_suggestions(monkeypatch):
    import asyncio
    import json

    suggestions = [
        FieldSuggestion(
            suggestion_id="s1",
            field_key="company_name",
            field_label="公司名称",
            targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
        ),
        FieldSuggestion(
            suggestion_id="s2",
            field_key="report_date",
            field_label="报告日期",
            targets=[SuggestionTarget(block_id="p_002", block_uid="u2", text="日期")],
        ),
    ]
    content = json.dumps(
        {
            "suggestions": [
                {"suggestion_id": "s1", "field_label": "企业名称"},
                {"suggestion_id": "s1", "field_label": "重复项"},
                {"suggestion_id": "unknown", "field_label": "未知项"},
            ]
        },
        ensure_ascii=False,
    )
    body = json.dumps(
        {"choices": [{"message": {"content": content}}]},
        ensure_ascii=False,
    ).encode("utf-8")

    class FakeResponse:
        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self):
            yield body

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method, url, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: FakeClient())
    refined, accepted = asyncio.run(
        OpenAICompatibleRefiner(
            "https://llm.example",
            "model",
            "key",
        ).refine_with_outcome(suggestions)
    )

    assert accepted is True
    assert [item.suggestion_id for item in refined] == ["s1", "s2"]
    assert [item.field_label for item in refined] == ["企业名称", "报告日期"]
    assert refined[0].field_key == suggestions[0].field_key
    assert refined[0].targets == suggestions[0].targets


def test_llm_circuit_opens_after_bounded_remote_failures(monkeypatch):
    import asyncio

    calls = []

    class FailingClient:
        async def __aenter__(self):
            raise RuntimeError("provider down")

        async def __aexit__(self, *args):
            return None

    def client_factory(**kwargs):
        calls.append(kwargs)
        return FailingClient()

    monkeypatch.setattr("httpx.AsyncClient", client_factory)
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
    )
    refiner = OpenAICompatibleRefiner(
        "https://llm.example",
        "model",
        "key",
        circuit_failure_threshold=2,
        circuit_open_seconds=60,
    )

    async def scenario():
        return [
            await refiner.refine_with_outcome([suggestion])
            for _ in range(3)
        ]

    results = asyncio.run(scenario())
    assert all(values == [suggestion] and accepted is False for values, accepted in results)
    assert len(calls) == 2



def test_llm_circuit_recovers_after_half_open_probe(monkeypatch):
    import asyncio
    import json

    clock = [100.0]
    monkeypatch.setattr(
        "reportflow.llm_refiner.time.monotonic",
        lambda: clock[0],
    )
    calls = []
    content = json.dumps(
        {"suggestions": [{"suggestion_id": "s1", "field_label": "企业名称"}]},
        ensure_ascii=False,
    )
    body = json.dumps(
        {"choices": [{"message": {"content": content}}]},
        ensure_ascii=False,
    ).encode("utf-8")

    class FailingClient:
        async def __aenter__(self):
            raise RuntimeError("provider down")

        async def __aexit__(self, *args):
            return None

    class SuccessfulResponse:
        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self):
            yield body

    class SuccessfulClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method, url, **kwargs):
            return SuccessfulResponse()

    def client_factory(**kwargs):
        calls.append(kwargs)
        return FailingClient() if len(calls) == 1 else SuccessfulClient()

    monkeypatch.setattr("httpx.AsyncClient", client_factory)
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
    )
    refiner = OpenAICompatibleRefiner(
        "https://llm.example",
        "model",
        "key",
        circuit_failure_threshold=1,
        circuit_open_seconds=10,
    )

    async def scenario():
        first = await refiner.refine_with_outcome([suggestion])
        skipped = await refiner.refine_with_outcome([suggestion])
        clock[0] = 111.0
        recovered = await refiner.refine_with_outcome([suggestion])
        normal = await refiner.refine_with_outcome([suggestion])
        return first, skipped, recovered, normal

    first, skipped, recovered, normal = asyncio.run(scenario())
    assert first[1] is False
    assert skipped[1] is False
    assert recovered[1] is True
    assert recovered[0][0].field_label == "企业名称"
    assert normal[1] is True
    assert len(calls) == 3

def test_llm_bulkhead_capacity_falls_back_without_network(monkeypatch):
    import asyncio

    def forbidden_client(**kwargs):
        raise AssertionError("bulkhead rejection must not call provider")

    monkeypatch.setattr("httpx.AsyncClient", forbidden_client)
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
    )
    refiner = OpenAICompatibleRefiner(
        "https://llm.example",
        "model",
        "key",
        max_concurrent_requests=1,
        acquire_timeout_seconds=0.01,
    )

    async def scenario():
        await refiner._semaphore.acquire()
        try:
            return await refiner.refine_with_outcome([suggestion])
        finally:
            refiner._semaphore.release()

    values, accepted = asyncio.run(scenario())
    assert values == [suggestion]
    assert accepted is False


def test_llm_total_timeout_is_hard_and_fail_open(monkeypatch):
    import asyncio
    import time

    class SlowResponse:
        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self):
            await asyncio.sleep(1)
            yield b"{}"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method, url, **kwargs):
            return SlowResponse()

    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: FakeClient())
    suggestion = FieldSuggestion(
        suggestion_id="s1",
        field_key="company_name",
        field_label="公司名称",
        targets=[SuggestionTarget(block_id="p_001", block_uid="u1", text="公司")],
    )
    refiner = OpenAICompatibleRefiner(
        "https://llm.example",
        "model",
        "key",
        timeout=0.05,
        acquire_timeout_seconds=0.01,
    )
    started = time.monotonic()
    values, accepted = asyncio.run(refiner.refine_with_outcome([suggestion]))

    assert time.monotonic() - started < 0.5
    assert values == [suggestion]
    assert accepted is False


def test_deepseek_resilience_settings_are_wired_to_refiner():
    settings = Settings(
        DEEPSEEK_API_KEY="runtime-secret",
        DEEPSEEK_MAX_CONCURRENT_REQUESTS=7,
        DEEPSEEK_ACQUIRE_TIMEOUT_SECONDS=0.25,
        DEEPSEEK_CIRCUIT_FAILURE_THRESHOLD=4,
        DEEPSEEK_CIRCUIT_OPEN_SECONDS=45,
        _env_file=None,
    )
    refiner = _refiner(settings)

    assert refiner is not None
    assert refiner.max_concurrent_requests == 7
    assert refiner.acquire_timeout_seconds == 0.25
    assert refiner.circuit_failure_threshold == 4
    assert refiner.circuit_open_seconds == 45

def test_production_error_contract_is_stable_and_does_not_echo_input():
    from fastapi import HTTPException
    from pydantic import BaseModel, Field
    from reportflow.production_api import create_production_app

    class Payload(BaseModel):
        value: int = Field(gt=0)

    async def forbidden_endpoint():
        raise HTTPException(status_code=403, detail="internal role detail")

    async def validation_endpoint(payload: Payload):
        return payload

    async def scenario() -> None:
        app = create_production_app(Settings(_env_file=None))
        app.add_api_route("/test-forbidden", forbidden_endpoint, methods=["GET"])
        app.add_api_route("/test-validation", validation_endpoint, methods=["POST"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            forbidden = await client.get("/test-forbidden", headers={"X-Request-ID": "error-contract"})
            invalid = await client.post(
                "/test-validation",
                headers={"Content-Type": "application/json"},
                json={"value": "sensitive-input"},
            )
        assert forbidden.status_code == 403
        assert forbidden.json() == {"code": "FORBIDDEN", "message": "无权执行此操作"}
        assert forbidden.headers["X-Request-ID"] == "error-contract"
        assert invalid.status_code == 422
        assert invalid.json()["code"] == "REQUEST_VALIDATION_FAILED"
        assert "input" not in invalid.text
        assert "sensitive-input" not in invalid.text

    import asyncio

    asyncio.run(scenario())


def test_json_body_limit_rejects_chunked_request_without_content_length():
    from reportflow.production_api import create_production_app

    async def endpoint(request: Request):
        return {"size": len(await request.body())}

    async def chunks():
        yield b"{" + b'"value":"' + b"x" * 2048 + b'"}'

    async def scenario() -> None:
        app = create_production_app(
            Settings(REPORTFLOW_MAX_JSON_BODY_BYTES=1024, _env_file=None)
        )
        app.add_api_route("/test-chunked-json", endpoint, methods=["POST"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/test-chunked-json",
                headers={"Content-Type": "application/json"},
                content=chunks(),
            )
        assert response.status_code == 413
        assert response.json()["code"] == "REQUEST_BODY_TOO_LARGE"

    import asyncio

    asyncio.run(scenario())


def test_empty_deepseek_key_disables_optional_refiner():
    settings = Settings(DEEPSEEK_API_KEY="", DEEPSEEK_TIMEOUT=7, _env_file=None)

    assert _refiner(settings) is None


def test_artifact_retention_requires_explicit_cleanup_pair():
    with pytest.raises(ValueError, match="同时配置"):
        Settings(REPORTFLOW_ARTIFACT_RETENTION_DAYS=90, _env_file=None)
    with pytest.raises(ValueError, match="同时配置"):
        Settings(REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=True, _env_file=None)

    settings = Settings(
        REPORTFLOW_ARTIFACT_RETENTION_DAYS=90,
        REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=True,
        _env_file=None,
    )
    assert settings.artifact_retention_days == 90
    assert settings.artifact_cleanup_enabled is True

    with pytest.raises(ValueError, match="S3 单次删除最坏超时"):
        Settings(
            REPORTFLOW_ARTIFACT_RETENTION_DAYS=90,
            REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=True,
            REPORTFLOW_ARTIFACT_CLEANUP_LEASE_SECONDS=30,
            _env_file=None,
        )


def test_image_asset_cleanup_requires_explicit_approval_gate():
    common = {
        "REPORTFLOW_IMAGE_ASSET_RETENTION_HOURS": 168,
        "REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED": True,
        "_env_file": None,
    }
    with pytest.raises(ValueError, match="APPROVED=true"):
        Settings(**common)

    approved = Settings(
        **common,
        REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED=True,
    )
    assert approved.image_asset_cleanup_enabled is True
    assert approved.image_asset_cleanup_approved is True

    with pytest.raises(ValueError, match="不能在清理关闭时单独启用"):
        Settings(
            REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED=True,
            _env_file=None,
        )


def test_upload_filename_cannot_escape_or_inject_headers():
    assert ProductionTemplateService.normalize_filename(r"C:\tmp\report.docx") == "report.docx"

    with pytest.raises(ValueError):
        ProductionTemplateService.normalize_filename("report\n.docx")


def test_docx_container_rejects_zip_path_escape():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", b"<types/>")
        archive.writestr("word/document.xml", b"<document/>")
        archive.writestr("../outside", b"x")

    service = ProductionTemplateService(
        SimpleNamespace(settings=Settings(_env_file=None))
    )
    with pytest.raises(ValueError):
        service.parse_upload(output.getvalue(), "report.docx")


def test_docx_container_rejects_extreme_compression_ratio():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", b"<types/>")
        archive.writestr("word/document.xml", b"<document/>")
        archive.writestr("word/large.xml", b"x" * 2_000_000)

    settings = Settings(REPORTFLOW_MAX_DOCX_COMPRESSION_RATIO=10, _env_file=None)
    service = ProductionTemplateService(SimpleNamespace(settings=settings))
    with pytest.raises(ValueError, match="压缩比"):
        service.parse_upload(output.getvalue(), "report.docx")


def test_rate_limiter_is_distributed_and_returns_retry_after():
    from types import SimpleNamespace
    from reportflow.production_api import create_production_app

    class FakePipeline:
        def __init__(self, owner):
            self.owner = owner
            self.keys = []

        def incr(self, key):
            self.keys.append(key)

        def expire(self, key, seconds):
            return None

        async def execute(self):
            results = []
            for key in self.keys:
                self.owner.counts[key] = self.owner.counts.get(key, 0) + 1
                results.extend((self.owner.counts[key], True))
            return results

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class FakeRedis:
        def __init__(self):
            self.counts = {}

        def pipeline(self, transaction=True):
            return FakePipeline(self)

    async def scenario() -> None:
        app = create_production_app(
            Settings(REPORTFLOW_RATE_LIMIT_REQUESTS=1, _env_file=None)
        )
        app.state.runtime = SimpleNamespace(queue=SimpleNamespace(redis=FakeRedis()))

        async def endpoint():
            return {"ok": True}

        app.add_api_route("/test-rate-limit", endpoint, methods=["GET"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = await client.get("/test-rate-limit")
            second = await client.get("/test-rate-limit")
        assert first.status_code == 200
        assert second.status_code == 429
        assert second.headers["Retry-After"].isdigit()

        source_app = create_production_app(
            Settings(
                REPORTFLOW_RATE_LIMIT_REQUESTS=1,
                REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS=2,
                _env_file=None,
            )
        )
        source_app.state.runtime = SimpleNamespace(
            queue=SimpleNamespace(redis=FakeRedis())
        )
        source_app.add_api_route("/test-source-limit", endpoint, methods=["GET"])
        source_transport = httpx.ASGITransport(app=source_app)
        async with httpx.AsyncClient(
            transport=source_transport,
            base_url="http://test",
        ) as client:
            responses = [
                await client.get(
                    "/test-source-limit",
                    headers={"Authorization": f"Bearer random-{index}"},
                )
                for index in range(3)
            ]
        assert [response.status_code for response in responses] == [200, 200, 429]

    import asyncio

    asyncio.run(scenario())


def test_rate_limiter_fails_closed_when_production_redis_is_unavailable():
    from types import SimpleNamespace
    from reportflow.production_api import create_production_app

    class DownRedis:
        def pipeline(self, transaction=True):
            raise RuntimeError("redis down")

    async def scenario() -> None:
        settings = Settings(
            **PRODUCTION_CONNECTIONS,
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
            _env_file=None,
        )
        app = create_production_app(settings)
        app.state.runtime = SimpleNamespace(queue=SimpleNamespace(redis=DownRedis()))

        async def endpoint():
            return {"ok": True}

        app.add_api_route("/test-rate-limit-down", endpoint, methods=["GET"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/test-rate-limit-down")
        assert response.status_code == 503
        assert response.json()["code"] == "RATE_LIMIT_UNAVAILABLE"

    import asyncio

    asyncio.run(scenario())


def test_production_liveness_and_metrics_expose_request_id():
    from reportflow.production_api import create_production_app

    async def scenario() -> None:
        app = create_production_app(Settings(_env_file=None))

        async def explode():
            raise RuntimeError("internal detail must not escape")

        async def database_failure():
            raise SQLAlchemyError("database endpoint and credentials must not escape")

        app.add_api_route("/test-unhandled", explode, methods=["GET"])
        app.add_api_route("/test-database-failure", database_failure, methods=["GET"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health/live", headers={"X-Request-ID": "request-test"})
            invalid = await client.get("/health/live", headers={"X-Request-ID": "x" * 129})
            metrics = await client.get("/metrics")
            docs = await client.get("/docs")
            oversized = await client.post(
                "/api/v1/generation-jobs",
                headers={"Content-Type": "application/json", "Content-Length": "999999999"},
                content=b"{}",
            )
            error_transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=error_transport, base_url="http://test") as error_client:
                unhandled = await error_client.get("/test-unhandled", headers={"X-Request-ID": "error-test"})
                database_error = await error_client.get(
                    "/test-database-failure", headers={"X-Request-ID": "database-error-test"}
                )
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert response.headers["X-Request-ID"] == "request-test"
        assert invalid.status_code == 200
        assert invalid.headers["X-Request-ID"] != "x" * 129
        assert "\n" not in invalid.headers["X-Request-ID"]
        assert metrics.status_code == 200
        assert docs.status_code == 404
        assert b"reportflow_http_requests_total" in metrics.content
        assert b"reportflow_process_info{component=\"api\"} 1.0" in metrics.content
        assert oversized.status_code == 413
        assert unhandled.status_code == 500
        assert unhandled.json() == {"code": "INTERNAL_ERROR", "message": "服务内部错误"}
        assert unhandled.headers["X-Request-ID"] == "error-test"
        assert database_error.status_code == 503
        assert database_error.json() == {
            "code": "DATABASE_UNAVAILABLE",
            "message": "数据库暂时不可用",
        }
        assert database_error.headers["X-Request-ID"] == "database-error-test"
        assert database_error.headers["Retry-After"] == "5"
        assert "credentials" not in database_error.text

    import asyncio

    asyncio.run(scenario())


def test_security_event_can_be_persisted_without_known_tenant():
    async def scenario() -> None:
        from reportflow.db import Base
        from reportflow.repositories import SecurityEventRepository

        engine, session_factory = create_engine_and_session("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        event = await SecurityEventRepository(session_factory).append(
            tenant_id=None,
            request_id="request-1",
            action="security.authentication_rejected",
            resource_type="http_request",
            resource_id="/api/v1/templates",
            outcome="failure",
            metadata={"reason": "invalid_credentials"},
        )
        assert isinstance(event, SecurityEvent)
        assert event.tenant_id is None
        assert event.metadata_json == {"reason": "invalid_credentials"}
        await engine.dispose()

    asyncio.run(scenario())


def test_worker_schema_gate_skips_only_development(monkeypatch):
    from types import SimpleNamespace

    from reportflow.generation_worker import verify_worker_schema

    calls = []

    async def fake_verify(engine):
        calls.append(engine)

    monkeypatch.setattr("reportflow.generation_worker.verify_schema_revision", fake_verify)
    asyncio.run(verify_worker_schema(SimpleNamespace(settings=SimpleNamespace(environment="development"), engine="dev")))
    assert calls == []
    asyncio.run(verify_worker_schema(SimpleNamespace(settings=SimpleNamespace(environment="production"), engine="prod")))
    assert calls == ["prod"]


def test_invalid_authentication_persists_security_event():
    class RejectingAuthenticator:
        def authenticate(self, *_args):
            raise AuthError("invalid")

    class RecordingSecurityEvents:
        def __init__(self):
            self.events = []

        async def append(self, **kwargs):
            self.events.append(kwargs)

    async def scenario() -> None:
        app = create_production_app(
            Settings(
                REPORTFLOW_ENVIRONMENT="development",
                REPORTFLOW_RATE_LIMIT_ENABLED=False,
                _env_file=None,
            )
        )
        security_events = RecordingSecurityEvents()
        app.state.authenticator = RejectingAuthenticator()
        app.state.runtime = SimpleNamespace(security_events=security_events)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/templates")
        assert response.status_code == 401
        assert security_events.events[0]["action"] == "security.authentication_rejected"
        assert security_events.events[0]["tenant_id"] is None
        assert security_events.events[0]["metadata"] == {"reason": "invalid_credentials"}

    asyncio.run(scenario())





def test_database_membership_overrides_token_admin_and_persists_security_event():
    class MemberAuthenticator:
        def authenticate(self, *_args):
            return Principal(
                subject="member-subject",
                tenant_id="tenant-1",
                roles=("admin",),
            )

    class MemberIdentities:
        async def ensure_principal(self, _principal):
            return "user-1"

        async def effective_roles(self, tenant_id, user_id):
            assert tenant_id == "tenant-1"
            assert user_id == "user-1"
            return ("member",)

    class RecordingSecurityEvents:
        def __init__(self):
            self.events = []

        async def append(self, **kwargs):
            self.events.append(kwargs)

    async def scenario() -> None:
        app = create_production_app(
            Settings(
                REPORTFLOW_ENVIRONMENT="development",
                REPORTFLOW_RATE_LIMIT_ENABLED=False,
                _env_file=None,
            )
        )
        security_events = RecordingSecurityEvents()
        app.state.authenticator = MemberAuthenticator()
        app.state.runtime = SimpleNamespace(
            identities=MemberIdentities(),
            security_events=security_events,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await client.post("/api/v1/templates/version-1/archive")

        assert response.status_code == 403
        assert response.json() == {
            "code": "FORBIDDEN",
            "message": "无权执行此操作",
        }
        assert security_events.events == [
            {
                "tenant_id": "tenant-1",
                "actor_id": "user-1",
                "request_id": response.headers["X-Request-ID"],
                "action": "security.authorization_denied",
                "resource_type": "http_request",
                "resource_id": "/api/v1/templates/version-1/archive",
                "outcome": "failure",
                "metadata": {
                    "reason": "required_role",
                    "required_role": "editor",
                },
            }
        ]

    asyncio.run(scenario())


def test_identity_provider_unavailable_returns_retryable_503_and_security_event():
    class UnavailableAuthenticator:
        def authenticate(self, *_args):
            raise AuthUnavailable("idp unavailable")

    class RecordingSecurityEvents:
        def __init__(self):
            self.events = []

        async def append(self, **kwargs):
            self.events.append(kwargs)

    async def scenario() -> None:
        app = create_production_app(
            Settings(
                REPORTFLOW_ENVIRONMENT="development",
                REPORTFLOW_RATE_LIMIT_ENABLED=False,
                _env_file=None,
            )
        )
        security_events = RecordingSecurityEvents()
        app.state.authenticator = UnavailableAuthenticator()
        app.state.runtime = SimpleNamespace(security_events=security_events)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/templates")
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert response.json() == {
            "code": "DEPENDENCY_UNAVAILABLE",
            "message": "服务暂不可用",
        }
        assert security_events.events[0]["action"] == "security.authentication_unavailable"
        assert security_events.events[0]["tenant_id"] is None
        assert security_events.events[0]["metadata"] == {
            "reason": "identity_provider_unavailable"
        }

    asyncio.run(scenario())

def test_production_requires_s3_server_side_encryption():
    connections_without_sse = {
        key: value
        for key, value in PRODUCTION_CONNECTIONS.items()
        if key != "REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION"
    }
    with pytest.raises(ValueError, match="S3 服务端加密"):
        Settings(
            **connections_without_sse,
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
            _env_file=None,
        )


def test_s3_encryption_settings_fail_closed():
    with pytest.raises(ValueError, match="只支持 AES256"):
        Settings(
            REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="invalid",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="必须配置 KMS key ID"):
        Settings(
            REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="aws:kms",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="只能用于 S3 aws:kms"):
        Settings(
            REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="AES256",
            REPORTFLOW_S3_KMS_KEY_ID="unexpected-key",
            _env_file=None,
        )
    settings = Settings(
        REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="aws:kms",
        REPORTFLOW_S3_KMS_KEY_ID="canonical-key-id",
        REPORTFLOW_S3_BUCKET_KEY_ENABLED=True,
        _env_file=None,
    )
    assert settings.s3_kms_key_id.get_secret_value() == "canonical-key-id"



def test_production_requires_s3_bucket_versioning():
    connections = {
        key: value
        for key, value in PRODUCTION_CONNECTIONS.items()
        if key != "REPORTFLOW_S3_REQUIRE_VERSIONING"
    }
    with pytest.raises(ValueError, match="bucket versioning"):
        Settings(
            **connections,
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_OIDC_ISSUER="https://issuer.example",
            REPORTFLOW_OIDC_AUDIENCE="reportflow",
            REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
            REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
            _env_file=None,
        )
