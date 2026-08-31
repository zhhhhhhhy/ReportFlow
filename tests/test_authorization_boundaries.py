from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from reportflow.auth import AuthError, Principal, TokenAuthenticator
from reportflow.config import Settings
from reportflow.production_api import create_production_app


def test_oidc_tenant_claims_and_subject_fail_closed_when_ambiguous():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    settings = Settings(
        REPORTFLOW_OIDC_ISSUER="https://issuer.example",
        REPORTFLOW_OIDC_AUDIENCE="reportflow",
        REPORTFLOW_OIDC_JWKS_URL="https://issuer.example/jwks",
        _env_file=None,
    )
    authenticator = TokenAuthenticator(settings)

    class SigningKey:
        key = private_key.public_key()
        key_id = "test-key"
        algorithm_name = "RS256"

    class JwksClient:
        def get_signing_keys(self, refresh=False):
            return [SigningKey()]

        @staticmethod
        def match_kid(keys, kid):
            return next((key for key in keys if key.key_id == kid), None)

    authenticator._jwks_client = JwksClient()

    def token(**overrides):
        claims = {
            "sub": "user-1",
            "tenant_id": "tenant-a",
            "iss": settings.oidc_issuer,
            "aud": settings.oidc_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        }
        claims.update(overrides)
        return jwt.encode(
            claims,
            private_key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )

    same_tenant = authenticator.authenticate(
        f'Bearer {token(reportflow_tenant_id="tenant-a", roles=["member", "root"])}'
    )
    assert same_tenant.tenant_id == "tenant-a"
    assert same_tenant.roles == ("member",)

    with pytest.raises(AuthError, match="tenant claim 冲突"):
        authenticator.authenticate(
            f'Bearer {token(reportflow_tenant_id="tenant-b")}'
        )
    with pytest.raises(AuthError, match="tenant_id 无效"):
        authenticator.authenticate(
            f'Bearer {token(tenant_id="", reportflow_tenant_id="tenant-a")}'
        )
    with pytest.raises(AuthError, match="tenant_id 无效"):
        authenticator.authenticate(f'Bearer {token(tenant_id=" tenant-a")}')
    with pytest.raises(AuthError, match="tenant_id 无效"):
        authenticator.authenticate(f'Bearer {token(tenant_id="tenant\tadmin")}')
    with pytest.raises(AuthError, match="sub 无效"):
        authenticator.authenticate(f'Bearer {token(sub="user-1\nadmin")}')


@pytest.mark.parametrize(
    "path",
    (
        "/api/v1/templates/version-1",
        "/api/v1/templates/version-1/suggestions",
        "/api/v1/generation-jobs/job-1",
        "/api/v1/artifacts/artifact-1/download",
    ),
)
def test_read_routes_require_current_database_membership(path: str):
    class Authenticator:
        def authenticate(self, *_args):
            return Principal(
                subject="departed-user",
                tenant_id="tenant-1",
                roles=("admin",),
            )

    class RevokedIdentities:
        async def ensure_principal(self, _principal):
            return "user-1"

        async def effective_roles(self, tenant_id, user_id):
            assert (tenant_id, user_id) == ("tenant-1", "user-1")
            return ()

    class SecurityEvents:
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
        security_events = SecurityEvents()
        app.state.authenticator = Authenticator()
        app.state.runtime = SimpleNamespace(
            identities=RevokedIdentities(),
            security_events=security_events,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await client.get(path)

        assert response.status_code == 403
        assert response.json() == {
            "code": "FORBIDDEN",
            "message": "无权执行此操作",
        }
        assert security_events.events[0]["action"] == "security.authorization_denied"
        assert security_events.events[0]["metadata"] == {
            "reason": "required_role",
            "required_role": "member",
        }

    asyncio.run(scenario())
