from __future__ import annotations

import string


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def validate_tenant_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("token 缺少 tenant_id")
    if (
        not value
        or value != value.strip()
        or len(value) > 36
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or _has_control_characters(value)
    ):
        raise ValueError("tenant_id 无效")
    return value


def validate_subject(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or _has_control_characters(value)
    ):
        raise ValueError("subject 无效")
    return value


def validate_identity_text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} 无效")
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > limit
        or _has_control_characters(normalized)
    ):
        raise ValueError(f"{name} 无效")
    return normalized


def validate_request_id(value: object) -> str:
    allowed = frozenset(string.ascii_letters + string.digits + "-_.:")
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or any(character not in allowed for character in value)
    ):
        raise ValueError("request_id 无效")
    return value

