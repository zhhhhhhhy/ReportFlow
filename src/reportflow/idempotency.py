from __future__ import annotations

import hashlib


IDEMPOTENCY_KEY_MAX_LENGTH = 255
IDEMPOTENCY_DIGEST_DOMAIN = b"reportflow-idempotency-v1\x00"
def validate_idempotency_key(value: object) -> str:
    """Validate the opaque HTTP key without normalizing its identity."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > IDEMPOTENCY_KEY_MAX_LENGTH
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError("Idempotency-Key 无效")
    return value


def digest_idempotency_key(value: object) -> str:
    key = validate_idempotency_key(value)
    return hashlib.sha256(IDEMPOTENCY_DIGEST_DOMAIN + key.encode("utf-8")).hexdigest()
