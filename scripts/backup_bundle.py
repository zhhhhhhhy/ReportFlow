#!/usr/bin/env python3
"""Create and verify a signed PostgreSQL/object-store backup bundle."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

try:
    from .recovery_manifest import RecoveryVerificationError, build_manifest, verify_manifest
except ImportError:  # pragma: no cover - direct script execution
    from recovery_manifest import RecoveryVerificationError, build_manifest, verify_manifest

BUNDLE_FORMAT = "reportflow-backup-bundle-v2"
SIGNATURE_ALGORITHM = "Ed25519"
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_KEY_BYTES = 64 * 1024
KEY_ID_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")


def _open_read_only_no_follow(path: Path, label: str) -> int:
    if path.is_symlink():
        raise RecoveryVerificationError(f"{label} 不能是符号链接")
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(path, flags)
    except OSError as exc:
        raise RecoveryVerificationError(f"无法读取 {label}") from exc


def _stable_stat_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _sha256(path: Path) -> tuple[int, str]:
    fd = _open_read_only_no_follow(path, "database dump")
    digest = hashlib.sha256()
    size = 0
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RecoveryVerificationError("database dump must be a regular file")
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
        after = os.fstat(fd)
        if _stable_stat_signature(before) != _stable_stat_signature(after) or size != after.st_size:
            raise RecoveryVerificationError("database dump 在校验期间发生变化")
    finally:
        os.close(fd)
    return size, digest.hexdigest()


def _read_bounded_regular_file(
    path: str | Path,
    *,
    label: str,
    max_bytes: int,
    private: bool = False,
) -> bytes:
    raw_path = Path(path)
    fd = _open_read_only_no_follow(raw_path, label)
    chunks: list[bytes] = []
    total = 0
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RecoveryVerificationError(f"{label} 必须是普通文件")
        if private and os.name == "posix" and stat.S_IMODE(before.st_mode) & 0o077:
            raise RecoveryVerificationError(f"{label} 权限必须禁止 group/other 访问")
        if before.st_size > max_bytes:
            raise RecoveryVerificationError(f"{label} 超过大小限制")
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RecoveryVerificationError(f"{label} 超过大小限制")
            chunks.append(chunk)
        after = os.fstat(fd)
        if _stable_stat_signature(before) != _stable_stat_signature(after) or total != after.st_size:
            raise RecoveryVerificationError(f"{label} 在读取期间发生变化")
    finally:
        os.close(fd)
    return b"".join(chunks)


def load_private_signing_key(path: str | Path) -> Ed25519PrivateKey:
    encoded = _read_bounded_regular_file(
        path,
        label="backup signing private key",
        max_bytes=MAX_KEY_BYTES,
        private=True,
    )
    try:
        key = serialization.load_pem_private_key(encoded, password=None)
    except (TypeError, ValueError) as exc:
        raise RecoveryVerificationError("backup signing private key 格式无效") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise RecoveryVerificationError("backup signing private key 必须是 Ed25519")
    return key


def load_public_verification_key(path: str | Path) -> Ed25519PublicKey:
    encoded = _read_bounded_regular_file(
        path,
        label="backup verification public key",
        max_bytes=MAX_KEY_BYTES,
    )
    try:
        key = serialization.load_pem_public_key(encoded)
    except (TypeError, ValueError) as exc:
        raise RecoveryVerificationError("backup verification public key 格式无效") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise RecoveryVerificationError("backup verification public key 必须是 Ed25519")
    return key


def _validate_key_id(key_id: str) -> str:
    if not isinstance(key_id, str) or KEY_ID_PATTERN.fullmatch(key_id) is None:
        raise RecoveryVerificationError("backup signing key ID 无效")
    return key_id


def _canonical_bytes(value: dict) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RecoveryVerificationError("backup bundle 无法规范化") from exc


def _sign_bundle(
    payload: dict,
    signing_key: Ed25519PrivateKey,
    key_id: str,
) -> dict:
    if not isinstance(signing_key, Ed25519PrivateKey):
        raise RecoveryVerificationError("backup signing key 必须是 Ed25519")
    signed = dict(payload)
    signed["signature"] = {
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": _validate_key_id(key_id),
        "value": base64.b64encode(signing_key.sign(_canonical_bytes(payload))).decode("ascii"),
    }
    return signed


def _verify_bundle_signature(
    bundle: dict,
    verification_key: Ed25519PublicKey,
    expected_key_id: str,
) -> dict:
    if not isinstance(verification_key, Ed25519PublicKey):
        raise RecoveryVerificationError("backup verification key 必须是 Ed25519")
    signature = bundle.get("signature")
    if not isinstance(signature, dict) or set(signature) != {"algorithm", "key_id", "value"}:
        raise RecoveryVerificationError("backup bundle 缺少有效签名")
    if signature.get("algorithm") != SIGNATURE_ALGORITHM:
        raise RecoveryVerificationError("backup bundle 签名算法无效")
    trusted_key_id = _validate_key_id(expected_key_id)
    if signature.get("key_id") != trusted_key_id:
        raise RecoveryVerificationError("backup bundle signing key ID 不匹配")
    encoded = signature.get("value")
    if not isinstance(encoded, str):
        raise RecoveryVerificationError("backup bundle 签名编码无效")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RecoveryVerificationError("backup bundle 签名编码无效") from exc
    if len(decoded) != 64:
        raise RecoveryVerificationError("backup bundle 签名长度无效")
    payload = dict(bundle)
    payload.pop("signature", None)
    try:
        verification_key.verify(decoded, _canonical_bytes(payload))
    except InvalidSignature as exc:
        raise RecoveryVerificationError("backup bundle 签名验证失败") from exc
    if payload.get("format") != BUNDLE_FORMAT:
        raise RecoveryVerificationError("backup bundle 格式无效")
    return payload


def _ensure_outside(root: Path, candidate: Path, label: str) -> None:
    resolved_root = root.resolve()
    resolved_candidate = candidate.resolve()
    if resolved_candidate == resolved_root or resolved_root in resolved_candidate.parents:
        raise RecoveryVerificationError(f"{label} 不能位于对象根目录内")


def _write_new_bundle(path: Path, content: bytes) -> None:
    if path.is_symlink() or path.exists():
        raise RecoveryVerificationError("backup bundle 输出已存在，拒绝覆盖")
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = path.parent.resolve()
    target = parent / path.name
    if target.is_symlink() or target.exists():
        raise RecoveryVerificationError("backup bundle 输出已存在，拒绝覆盖")
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.tmp-",
        dir=parent,
    )
    temporary = Path(temporary_name)
    stream_open = True
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream_open = False
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError as exc:
            raise RecoveryVerificationError("backup bundle 输出已存在，拒绝覆盖") from exc
        except OSError as exc:
            raise RecoveryVerificationError("backup bundle 原子写入失败") from exc
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_fd = os.open(parent, directory_flags)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if stream_open:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def create_bundle(
    database_dump: str | Path,
    objects_root: str | Path,
    schema_revision: str,
    output: str | Path,
    *,
    signing_key: Ed25519PrivateKey,
    key_id: str,
) -> None:
    database_path = Path(database_dump)
    objects_path = Path(objects_root).resolve()
    raw_output = Path(output)
    output_path = raw_output.parent.resolve() / raw_output.name
    if not objects_path.is_dir():
        raise RecoveryVerificationError("对象根目录不存在")
    _ensure_outside(objects_path, database_path, "database dump")
    _ensure_outside(objects_path, output_path, "backup bundle")
    size_bytes, sha256 = _sha256(database_path)
    object_manifest = build_manifest(objects_path, schema_revision)
    payload = {
        "format": BUNDLE_FORMAT,
        "schema_revision": schema_revision,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database_dump": {"size_bytes": size_bytes, "sha256": sha256},
        "object_manifest": object_manifest,
    }
    bundle = _sign_bundle(payload, signing_key, key_id)
    encoded = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_BUNDLE_BYTES:
        raise RecoveryVerificationError("backup bundle 超过大小限制")
    _write_new_bundle(output_path, encoded)


def _read_bundle(path: str | Path) -> dict:
    encoded = _read_bounded_regular_file(
        path,
        label="backup bundle",
        max_bytes=MAX_BUNDLE_BYTES,
    )
    try:
        value = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecoveryVerificationError("无法读取 backup bundle") from exc
    if not isinstance(value, dict):
        raise RecoveryVerificationError("backup bundle 格式无效")
    return value


def verify_bundle(
    database_dump: str | Path,
    objects_root: str | Path,
    bundle_path: str | Path,
    expected_revision: str | None = None,
    *,
    verification_key: Ed25519PublicKey,
    expected_key_id: str,
) -> int:
    bundle = _verify_bundle_signature(
        _read_bundle(bundle_path),
        verification_key,
        expected_key_id,
    )
    revision = bundle.get("schema_revision")
    if not isinstance(revision, str) or not revision:
        raise RecoveryVerificationError("backup bundle 缺少 schema_revision")
    if expected_revision is not None and revision != expected_revision:
        raise RecoveryVerificationError(
            f"schema revision 不匹配: expected={expected_revision} actual={revision}"
        )
    database_meta = bundle.get("database_dump")
    if not isinstance(database_meta, dict):
        raise RecoveryVerificationError("backup bundle 缺少 database_dump")
    expected_size = database_meta.get("size_bytes")
    expected_sha256 = database_meta.get("sha256")
    if not isinstance(expected_size, int) or expected_size < 0:
        raise RecoveryVerificationError("database dump 大小无效")
    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(character not in "0123456789abcdef" for character in expected_sha256)
    ):
        raise RecoveryVerificationError("database dump 哈希无效")
    actual_size, actual_sha256 = _sha256(Path(database_dump))
    if actual_size != expected_size or actual_sha256 != expected_sha256:
        raise RecoveryVerificationError("database dump 校验失败")

    object_manifest = bundle.get("object_manifest")
    if not isinstance(object_manifest, dict):
        raise RecoveryVerificationError("backup bundle 缺少 object_manifest")
    if object_manifest.get("schema_revision") != revision:
        raise RecoveryVerificationError("对象清单 schema revision 与 bundle 不一致")
    with tempfile.TemporaryDirectory(prefix="reportflow-backup-verify-") as temporary:
        manifest_path = Path(temporary) / "objects.manifest.json"
        manifest_path.write_text(
            json.dumps(object_manifest, ensure_ascii=False),
            encoding="utf-8",
        )
        return verify_manifest(objects_root, manifest_path, expected_revision=revision)


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--database-dump", required=True)
    create.add_argument("--objects-root", required=True)
    create.add_argument("--schema-revision", required=True)
    create.add_argument("--output", required=True)
    create.add_argument("--private-key-file", required=True)
    create.add_argument("--key-id", required=True)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--database-dump", required=True)
    verify.add_argument("--objects-root", required=True)
    verify.add_argument("--bundle", required=True)
    verify.add_argument("--expected-revision")
    verify.add_argument("--public-key-file", required=True)
    verify.add_argument("--expected-key-id", required=True)

    args = parser.parse_args()
    if args.command == "create":
        signing_key = load_private_signing_key(args.private_key_file)
        create_bundle(
            args.database_dump,
            args.objects_root,
            args.schema_revision,
            args.output,
            signing_key=signing_key,
            key_id=args.key_id,
        )
        print(f"BACKUP_BUNDLE_CREATED output={Path(args.output).resolve()}")
        return 0
    verification_key = load_public_verification_key(args.public_key_file)
    count = verify_bundle(
        args.database_dump,
        args.objects_root,
        args.bundle,
        expected_revision=args.expected_revision,
        verification_key=verification_key,
        expected_key_id=args.expected_key_id,
    )
    print(f"BACKUP_BUNDLE_VERIFY_OK schema={args.expected_revision or 'recorded'} objects={count}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except RecoveryVerificationError as exc:
        raise SystemExit(f"BACKUP_BUNDLE_VERIFY_FAILED: {exc}")
