#!/usr/bin/env python3
"""Build and verify deterministic manifests for restored ReportFlow backups."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


class RecoveryVerificationError(ValueError):
    pass


def _resolve_root(root: str | Path) -> Path:
    path = Path(root).resolve()
    if not path.is_dir():
        raise RecoveryVerificationError(f"对象根目录不存在: {path}")
    return path


def _resolve_relative(root: Path, value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise RecoveryVerificationError("manifest 包含无效对象路径")
    relative = Path(value)
    if relative.is_absolute() or any(part in {"", ".."} for part in relative.parts):
        raise RecoveryVerificationError(f"manifest 对象路径越界: {value}")
    candidate = (root / relative).resolve()
    if candidate != root and root not in candidate.parents:
        raise RecoveryVerificationError(f"manifest 对象路径越界: {value}")
    return candidate


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_regular_files(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RecoveryVerificationError(f"恢复目录不允许符号链接: {path.relative_to(root)}")
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved != root and root not in resolved.parents:
            raise RecoveryVerificationError(f"恢复对象路径越界: {path.relative_to(root)}")
        yield path


def build_manifest(root: str | Path, schema_revision: str) -> dict:
    root_path = _resolve_root(root)
    if not schema_revision or len(schema_revision) > 64:
        raise RecoveryVerificationError("schema revision 无效")
    objects = []
    for path in _iter_regular_files(root_path):
        relative = path.relative_to(root_path).as_posix()
        objects.append(
            {
                "path": relative,
                "size_bytes": path.stat().st_size,
                "sha256": _sha256(path),
            }
        )
    return {
        "format": "reportflow-recovery-manifest-v1",
        "schema_revision": schema_revision,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "objects": objects,
    }


def write_manifest(root: str | Path, schema_revision: str, output: str | Path) -> None:
    manifest = build_manifest(root, schema_revision)
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def verify_manifest(
    root: str | Path,
    manifest_path: str | Path,
    expected_revision: str | None = None,
) -> int:
    root_path = _resolve_root(root)
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecoveryVerificationError("无法读取 recovery manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != "reportflow-recovery-manifest-v1":
        raise RecoveryVerificationError("recovery manifest 格式无效")
    revision = manifest.get("schema_revision")
    if not isinstance(revision, str) or not revision:
        raise RecoveryVerificationError("recovery manifest 缺少 schema_revision")
    if expected_revision is not None and revision != expected_revision:
        raise RecoveryVerificationError(
            f"schema revision 不匹配: expected={expected_revision} actual={revision}"
        )
    objects = manifest.get("objects")
    if not isinstance(objects, list):
        raise RecoveryVerificationError("recovery manifest 缺少 objects")
    seen: set[str] = set()
    for item in objects:
        if not isinstance(item, dict):
            raise RecoveryVerificationError("recovery manifest 对象项无效")
        relative = item.get("path")
        if not isinstance(relative, str) or relative in seen:
            raise RecoveryVerificationError("recovery manifest 包含重复或无效路径")
        seen.add(relative)
        path = _resolve_relative(root_path, relative)
        if not path.is_file():
            raise RecoveryVerificationError(f"恢复对象缺失: {relative}")
        expected_size = item.get("size_bytes")
        expected_sha256 = item.get("sha256")
        if not isinstance(expected_size, int) or expected_size < 0:
            raise RecoveryVerificationError(f"恢复对象大小无效: {relative}")
        if (
            not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in expected_sha256)
        ):
            raise RecoveryVerificationError(f"恢复对象哈希无效: {relative}")
        actual_size = path.stat().st_size
        actual_sha256 = _sha256(path)
        if actual_size != expected_size or actual_sha256 != expected_sha256:
            raise RecoveryVerificationError(
                f"恢复对象校验失败: {relative} "
                f"expected_size={expected_size} actual_size={actual_size}"
            )
    actual_files = {
        path.relative_to(root_path).as_posix()
        for path in _iter_regular_files(root_path)
    }
    extra_files = sorted(actual_files - seen)
    if extra_files:
        raise RecoveryVerificationError(
            f"恢复目录包含未列入 manifest 的对象: {extra_files[0]}"
        )
    return len(objects)


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--root", required=True)
    create.add_argument("--schema-revision", required=True)
    create.add_argument("--output", required=True)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--root", required=True)
    verify.add_argument("--manifest", required=True)
    verify.add_argument("--expected-revision")

    args = parser.parse_args()
    if args.command == "create":
        write_manifest(args.root, args.schema_revision, args.output)
        print(f"RECOVERY_MANIFEST_CREATED output={Path(args.output).resolve()}")
        return 0
    count = verify_manifest(args.root, args.manifest, args.expected_revision)
    revision = json.loads(Path(args.manifest).read_text(encoding="utf-8"))["schema_revision"]
    print(f"RECOVERY_VERIFY_OK schema={revision} objects={count}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except RecoveryVerificationError as exc:
        raise SystemExit(f"RECOVERY_VERIFY_FAILED: {exc}")
