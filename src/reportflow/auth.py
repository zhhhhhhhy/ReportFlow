from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from .identity_validation import validate_subject, validate_tenant_id

OIDC_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256")


class AuthError(PermissionError):
    pass


class AuthUnavailable(AuthError):
    """The configured identity provider cannot currently verify credentials."""


@dataclass(frozen=True)
class Principal:
    subject: str
    tenant_id: str
    roles: tuple[str, ...] = ()
    email: str | None = None
    user_id: str | None = None

    def has_role(self, role: str) -> bool:
        levels = {"member": 1, "editor": 2, "admin": 3}
        required = levels.get(role, 99)
        return max((levels.get(item, 0) for item in self.roles), default=0) >= required


class TokenAuthenticator:
    """JWT/OIDC verifier that fails closed outside explicitly enabled dev mode."""

    @staticmethod
    def _tenant_id(value: object) -> str:
        try:
            return validate_tenant_id(value)
        except ValueError as exc:
            raise AuthError(str(exc)) from exc

    @staticmethod
    def _subject(value: object) -> str:
        try:
            return validate_subject(value)
        except ValueError as exc:
            raise AuthError("token 的 sub 无效") from exc

    @classmethod
    def _tenant_claim(cls, claims: dict[str, Any]) -> str:
        primary_present = "tenant_id" in claims
        fallback_present = "reportflow_tenant_id" in claims
        if not primary_present and not fallback_present:
            raise AuthError("token 缺少 tenant_id")
        primary = cls._tenant_id(claims["tenant_id"]) if primary_present else None
        fallback = (
            cls._tenant_id(claims["reportflow_tenant_id"])
            if fallback_present
            else None
        )
        if primary is not None and fallback is not None and primary != fallback:
            raise AuthError("token 的 tenant claim 冲突")
        assert primary is not None or fallback is not None
        return primary if primary is not None else fallback

    def __init__(self, settings: Any):
        self.settings = settings
        self._jwks_client = None
        self._jwks_lock = threading.Lock()
        self._last_forced_refresh = float("-inf")
        self._jwks_unavailable_until = 0.0

    @staticmethod
    def _jwt_module():
        try:
            import jwt
        except ImportError as exc:  # pragma: no cover - dependency-gated
            raise AuthError("JWT 验证需要 PyJWT 依赖") from exc
        return jwt

    def _get_jwks_client(self, jwt):
        if self._jwks_client is None:
            self._jwks_client = jwt.PyJWKClient(
                self.settings.oidc_jwks_url,
                cache_jwk_set=True,
                cache_keys=False,
                lifespan=self.settings.oidc_jwks_cache_seconds,
                timeout=self.settings.oidc_timeout_seconds,
            )
        return self._jwks_client

    def _acquire_jwks_lock(self) -> None:
        if not self._jwks_lock.acquire(
            timeout=self.settings.oidc_jwks_lock_timeout_seconds,
        ):
            raise AuthUnavailable("OIDC JWKS 刷新繁忙")

    def _mark_jwks_unavailable(self) -> None:
        self._jwks_unavailable_until = (
            time.monotonic()
            + self.settings.oidc_jwks_min_refresh_interval_seconds
        )

    @staticmethod
    def _validated_header(jwt, token: str) -> tuple[str, str]:
        try:
            header = jwt.get_unverified_header(token)
        except Exception as exc:  # noqa: BLE001
            raise AuthError("Bearer token 无效") from exc
        algorithm = header.get("alg")
        key_id = header.get("kid")
        if algorithm not in OIDC_ALGORITHMS:
            raise AuthError("Bearer token 签名算法无效")
        if (
            not isinstance(key_id, str)
            or not key_id
            or len(key_id) > 255
            or any(ord(character) < 32 or ord(character) == 127 for character in key_id)
        ):
            raise AuthError("Bearer token 缺少有效 kid")
        return algorithm, key_id

    def _resolve_signing_key(self, jwt, key_id: str, algorithm: str):
        if time.monotonic() < self._jwks_unavailable_until:
            raise AuthUnavailable("OIDC JWKS 暂时不可用")
        self._acquire_jwks_lock()
        try:
            if time.monotonic() < self._jwks_unavailable_until:
                raise AuthUnavailable("OIDC JWKS 暂时不可用")
            client = self._get_jwks_client(jwt)
            signing_keys = client.get_signing_keys()
            signing_key = client.match_kid(signing_keys, key_id)
            if signing_key is None:
                now = time.monotonic()
                if (
                    now - self._last_forced_refresh
                    < self.settings.oidc_jwks_min_refresh_interval_seconds
                ):
                    raise AuthError("Bearer token 的 kid 未被信任")
                self._last_forced_refresh = now
                signing_keys = client.get_signing_keys(refresh=True)
                signing_key = client.match_kid(signing_keys, key_id)
            if signing_key is None:
                raise AuthError("Bearer token 的 kid 未被信任")
            if getattr(signing_key, "algorithm_name", None) != algorithm:
                raise AuthError("OIDC signing key 算法无效")
            self._jwks_unavailable_until = 0.0
            return signing_key.key
        except (AuthError, AuthUnavailable):
            raise
        except (
            jwt.PyJWKClientConnectionError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as exc:
            self._mark_jwks_unavailable()
            raise AuthUnavailable("OIDC JWKS 不可用") from exc
        except jwt.PyJWTError as exc:
            self._mark_jwks_unavailable()
            raise AuthUnavailable("OIDC JWKS 结构无效") from exc
        except Exception as exc:  # noqa: BLE001
            raise AuthError("Bearer token 无效") from exc
        finally:
            self._jwks_lock.release()

    def verify_jwks(self) -> None:
        """Force a bounded JWKS fetch and require a compatible signing key."""
        if not (
            self.settings.oidc_issuer
            and self.settings.oidc_audience
            and self.settings.oidc_jwks_url
        ):
            raise AuthUnavailable("OIDC 未完成配置")
        jwt = self._jwt_module()
        if time.monotonic() < self._jwks_unavailable_until:
            raise AuthUnavailable("OIDC JWKS 暂时不可用")
        self._acquire_jwks_lock()
        try:
            if time.monotonic() < self._jwks_unavailable_until:
                raise AuthUnavailable("OIDC JWKS 暂时不可用")
            self._last_forced_refresh = time.monotonic()
            signing_keys = self._get_jwks_client(jwt).get_signing_keys(refresh=True)
            if not any(
                getattr(key, "algorithm_name", None) in OIDC_ALGORITHMS
                for key in signing_keys
            ):
                raise AuthUnavailable("OIDC JWKS 没有兼容签名密钥")
            self._jwks_unavailable_until = 0.0
        except AuthUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            self._mark_jwks_unavailable()
            raise AuthUnavailable("OIDC JWKS 不可用") from exc
        finally:
            self._jwks_lock.release()

    def authenticate(
        self,
        authorization: str | None,
        demo_tenant_id: str | None = None,
    ) -> Principal:
        if (
            self.settings.dev_auth_enabled
            and self.settings.environment.lower() != "production"
            and demo_tenant_id
            and not authorization
        ):
            return Principal(
                subject="dev-user",
                tenant_id=self._tenant_id(demo_tenant_id),
                roles=("admin",),
            )

        if not authorization or not authorization.startswith("Bearer "):
            raise AuthError("需要 Bearer token")
        max_header_bytes = int(getattr(self.settings, "max_auth_header_bytes", 16 * 1024))
        if len(authorization.encode("utf-8", "ignore")) > max_header_bytes:
            raise AuthError("Bearer token 过长")
        token = authorization.removeprefix("Bearer ").strip()
        if not token:
            raise AuthError("Bearer token 为空")
        if not (
            self.settings.oidc_issuer
            and self.settings.oidc_audience
            and self.settings.oidc_jwks_url
        ):
            raise AuthError("OIDC 未完成配置")

        jwt = self._jwt_module()
        algorithm, key_id = self._validated_header(jwt, token)
        signing_key = self._resolve_signing_key(jwt, key_id, algorithm)
        try:
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=[algorithm],
                issuer=self.settings.oidc_issuer,
                audience=self.settings.oidc_audience,
                leeway=self.settings.oidc_leeway_seconds,
                options={"require": ["exp", "sub"]},
            )
        except Exception as exc:  # noqa: BLE001
            raise AuthError("Bearer token 无效") from exc

        tenant_id = self._tenant_claim(claims)
        subject = self._subject(claims.get("sub"))
        raw_roles = claims.get("roles", ())
        if isinstance(claims.get("realm_access"), dict):
            raw_roles = claims["realm_access"].get("roles", raw_roles)
        # A malformed string must not be treated as an iterable of role names.
        if isinstance(raw_roles, str) or not isinstance(raw_roles, (list, tuple, set)):
            raw_roles = ()
        roles = tuple(
            item
            for item in raw_roles
            if isinstance(item, str) and item in {"member", "editor", "admin"}
        )
        email_claim = claims.get("email")
        email = (
            email_claim
            if isinstance(email_claim, str)
            and len(email_claim) <= 320
            and not any(
                ord(character) < 32 or ord(character) == 127
                for character in email_claim
            )
            else None
        )
        return Principal(
            subject=subject,
            tenant_id=tenant_id,
            roles=roles,
            email=email,
        )


def require_role(principal: Principal, role: str) -> None:
    if not principal.has_role(role):
        raise AuthError("权限不足")
