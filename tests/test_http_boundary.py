from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import reportflow.production_api as production_api
from reportflow.auth import Principal
from reportflow.config import Settings
from reportflow.production_api import create_production_app


PRODUCTION_SETTINGS = {
    "REPORTFLOW_ENVIRONMENT": "production",
    "REPORTFLOW_DATABASE_URL": (
        "postgresql+asyncpg://reportflow:secret@db.example:5432/reportflow"
        "?ssl=verify-full"
    ),
    "REPORTFLOW_REDIS_URL": "rediss://redis.example:6380/0",
    "REPORTFLOW_S3_ENDPOINT_URL": "https://s3.example",
    "REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION": "AES256",
    "REPORTFLOW_S3_REQUIRE_VERSIONING": True,
    "REPORTFLOW_OIDC_ISSUER": "https://issuer.example",
    "REPORTFLOW_OIDC_AUDIENCE": "reportflow",
    "REPORTFLOW_OIDC_JWKS_URL": "https://issuer.example/jwks",
    "REPORTFLOW_API_ALLOWED_HOSTS": "reportflow.example",
}


def multipart_body(boundary: str, content: bytes) -> bytes:
    return (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="upload.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()


async def chunked(payload: bytes, *, delay_after_first: float = 0.0):
    for index, offset in enumerate(range(0, len(payload), 4096)):
        yield payload[offset : offset + 4096]
        if index == 0 and delay_after_first:
            await asyncio.sleep(delay_after_first)
        else:
            await asyncio.sleep(0)


def test_host_allowlist_and_production_browser_headers():
    async def scenario() -> None:
        app = create_production_app(Settings(**PRODUCTION_SETTINGS, _env_file=None))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://reportflow.example",
        ) as client:
            accepted = await client.get("/")
            rejected = await client.get("/", headers={"Host": "evil.example"})
            malformed_port = await client.get(
                "/",
                headers={"Host": "reportflow.example:not-a-port"},
            )

        assert accepted.status_code == 200
        assert accepted.headers["Strict-Transport-Security"] == "max-age=31536000"
        assert accepted.headers["X-Frame-Options"] == "DENY"
        assert accepted.headers["Permissions-Policy"] == (
            "camera=(), microphone=(), geolocation=()"
        )
        assert rejected.status_code == 400
        assert rejected.json() == {
            "code": "INVALID_HOST",
            "message": "请求 Host 不受信任",
        }
        assert rejected.headers["X-Content-Type-Options"] == "nosniff"
        assert rejected.headers["X-Request-ID"]
        assert malformed_port.status_code == 400
        assert malformed_port.json()["code"] == "INVALID_HOST"

    asyncio.run(scenario())


def test_production_rejects_docs_and_invalid_host_contracts():
    with pytest.raises(ValueError, match="OpenAPI"):
        Settings(**PRODUCTION_SETTINGS, REPORTFLOW_DOCS_ENABLED=True, _env_file=None)
    for invalid in ("", "*", "https://reportflow.example", "reportflow.example:443"):
        with pytest.raises(ValueError, match="Host 白名单"):
            Settings(REPORTFLOW_API_ALLOWED_HOSTS=invalid, _env_file=None)
    with pytest.raises(ValueError, match="重复"):
        Settings(
            REPORTFLOW_API_ALLOWED_HOSTS="reportflow.example,REPORTFLOW.EXAMPLE",
            _env_file=None,
        )


def test_upload_capacity_is_rejected_before_multipart_parsing():
    async def scenario() -> None:
        settings = Settings(
            REPORTFLOW_MAX_CONCURRENT_TEMPLATE_UPLOADS=1,
            REPORTFLOW_UPLOAD_ACQUIRE_TIMEOUT_SECONDS=0.1,
            REPORTFLOW_UPLOAD_RETRY_AFTER_SECONDS=7,
            _env_file=None,
        )
        app = create_production_app(settings)
        await app.state.upload_semaphore.acquire()
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/v1/image-assets",
                    files={"file": ("small.png", b"not-even-parsed", "image/png")},
                )
        finally:
            app.state.upload_semaphore.release()

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "7"
        assert response.json()["code"] == "UPLOAD_CAPACITY_EXCEEDED"

    asyncio.run(scenario())


def test_multipart_rejects_extra_files_fields_and_oversized_field():
    async def scenario() -> None:
        class FakeAuthenticator:
            def authenticate(self, authorization, demo_tenant):
                return Principal(subject="subject", tenant_id="tenant-a")

        class FakeIdentities:
            async def ensure_principal(self, principal):
                return "user-a"

            async def effective_roles(self, tenant_id, user_id):
                return ("member",)

        app = create_production_app(
            Settings(REPORTFLOW_RATE_LIMIT_ENABLED=False, _env_file=None)
        )
        app.state.authenticator = FakeAuthenticator()
        app.state.runtime = SimpleNamespace(identities=FakeIdentities())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            extra_file = await client.post(
                "/api/v1/image-assets",
                files=[
                    ("file", ("one.png", b"one", "image/png")),
                    ("file", ("two.png", b"two", "image/png")),
                ],
            )
            extra_field = await client.post(
                "/api/v1/image-assets",
                data={"unexpected": "value"},
                files={"file": ("one.png", b"one", "image/png")},
            )
            oversized_field = await client.post(
                "/api/v1/templates",
                data={"template_id": "x" * (64 * 1024 + 1)},
                files={"file": ("one.docx", b"one", "application/octet-stream")},
            )

        for response in (extra_file, extra_field, oversized_field):
            assert response.status_code == 400
            assert response.json()["code"] == "BAD_REQUEST"
            assert response.headers["X-Request-ID"]

    asyncio.run(scenario())


def test_chunked_multipart_limit_closes_spool_and_releases_slot(monkeypatch):
    async def scenario() -> None:
        created_spools = []
        real_spooled_file = tempfile.SpooledTemporaryFile

        def tracking_spool(*args, **kwargs):
            spool = real_spooled_file(*args, **kwargs)
            created_spools.append(spool)
            return spool

        monkeypatch.setattr(production_api.tempfile, "SpooledTemporaryFile", tracking_spool)
        settings = Settings(
            REPORTFLOW_MAX_CONCURRENT_TEMPLATE_UPLOADS=1,
            REPORTFLOW_MAX_IMAGE_ASSET_BYTES=1024,
            REPORTFLOW_MAX_MULTIPART_OVERHEAD_BYTES=65536,
            _env_file=None,
        )
        app = create_production_app(settings)
        boundary = "reportflow-limit"
        body = multipart_body(boundary, b"x" * 70000)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/image-assets",
                content=chunked(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )

        assert response.status_code == 413
        assert response.json()["code"] == "REQUEST_BODY_TOO_LARGE"
        assert created_spools and all(spool.closed for spool in created_spools)
        await asyncio.wait_for(app.state.upload_semaphore.acquire(), timeout=0.2)
        app.state.upload_semaphore.release()

    asyncio.run(scenario())


def test_chunked_multipart_body_timeout_closes_spool(monkeypatch):
    async def scenario() -> None:
        created_spools = []
        real_spooled_file = tempfile.SpooledTemporaryFile

        def tracking_spool(*args, **kwargs):
            spool = real_spooled_file(*args, **kwargs)
            created_spools.append(spool)
            return spool

        monkeypatch.setattr(production_api.tempfile, "SpooledTemporaryFile", tracking_spool)
        settings = Settings(
            REPORTFLOW_REQUEST_BODY_TIMEOUT_SECONDS=1,
            _env_file=None,
        )
        app = create_production_app(settings)
        boundary = "reportflow-timeout"
        body = multipart_body(boundary, b"small")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/image-assets",
                content=chunked(body, delay_after_first=1.2),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )

        assert response.status_code == 408
        assert response.json()["code"] == "REQUEST_BODY_TIMEOUT"
        assert created_spools and all(spool.closed for spool in created_spools)

    asyncio.run(scenario())


def test_upload_and_download_peaks_must_fit_shared_temp_budget():
    with pytest.raises(ValueError, match="共享临时存储预算"):
        Settings(
            REPORTFLOW_API_TEMP_SPOOL_BUDGET_BYTES=128 * 1024 * 1024,
            _env_file=None,
        )
