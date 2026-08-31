#!/usr/bin/env python3
"""Create and verify a signed, digest-pinned Kubernetes release bundle."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from reportflow.db import EXPECTED_SCHEMA_REVISION


ROOT = Path(__file__).resolve().parents[1]
BASE_MANIFEST_ROOT = ROOT / "deploy/kubernetes/base"
BUNDLE_FORMAT = "reportflow-release-bundle-v1"
SIGNATURE_ALGORITHM = "Ed25519"
PLACEHOLDER_IMAGE = (
    "reportflow.invalid/reportflow@sha256:"
    "0000000000000000000000000000000000000000000000000000000000000000"
)
SBOM_RELATIVE_PATH = "evidence/reportflow-sbom.cdx.json"
BUNDLE_RELATIVE_PATH = "release.bundle.json"
MAX_KEY_BYTES = 64 * 1024
MAX_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_SBOM_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
FULL_DIGEST = re.compile(r"\Asha256:[0-9a-f]{64}\Z")
SOURCE_REVISION = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
KEY_ID_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
REPOSITORY_SEGMENT = re.compile(r"\A[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
REGISTRY_SEGMENT = re.compile(
    r"\A(?:[a-z0-9]+(?:[.-][a-z0-9]+)*)(?::[1-9][0-9]{0,4})?\Z"
)
WORKLOADS = {
    "api-deployment.yaml": ("Deployment", "reportflow-api", "api"),
    "worker-deployment.yaml": ("Deployment", "reportflow-worker", "worker"),
    "migration-job.yaml": ("Job", "reportflow-migrate", "migrate"),
    "preflight-job.yaml": ("Job", "reportflow-preflight", "preflight"),
}
WORKLOAD_SECRET_BOUNDARIES = {
    "api-deployment.yaml": "reportflow-runtime",
    "worker-deployment.yaml": "reportflow-runtime",
    "migration-job.yaml": "reportflow-migration",
    "preflight-job.yaml": "reportflow-runtime",
}


class ReleaseVerificationError(RuntimeError):
    """A release artifact violates an integrity or trust boundary."""


def _open_read_only_no_follow(path: Path, label: str) -> int:
    if path.is_symlink():
        raise ReleaseVerificationError(f"{label} 不能是符号链接")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(path, flags)
    except OSError as exc:
        raise ReleaseVerificationError(f"无法读取 {label}") from exc


def _stat_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _read_bounded_regular_file(
    path: str | Path,
    *,
    label: str,
    max_bytes: int,
    private: bool = False,
) -> bytes:
    fd = _open_read_only_no_follow(Path(path), label)
    chunks: list[bytes] = []
    total = 0
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ReleaseVerificationError(f"{label} 必须是普通文件")
        if private and os.name == "posix" and stat.S_IMODE(before.st_mode) & 0o077:
            raise ReleaseVerificationError(f"{label} 权限必须禁止 group/other 访问")
        if before.st_size > max_bytes:
            raise ReleaseVerificationError(f"{label} 超过大小限制")
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ReleaseVerificationError(f"{label} 超过大小限制")
            chunks.append(chunk)
        after = os.fstat(fd)
        if _stat_signature(before) != _stat_signature(after) or total != after.st_size:
            raise ReleaseVerificationError(f"{label} 在读取期间发生变化")
    finally:
        os.close(fd)
    return b"".join(chunks)


def _canonical_bytes(value: dict[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ReleaseVerificationError("release bundle 无法规范化") from exc


def _validate_key_id(key_id: str) -> str:
    if not isinstance(key_id, str) or KEY_ID_PATTERN.fullmatch(key_id) is None:
        raise ReleaseVerificationError("release signing key ID 无效")
    return key_id


def load_private_signing_key(path: str | Path) -> Ed25519PrivateKey:
    encoded = _read_bounded_regular_file(
        path,
        label="release signing private key",
        max_bytes=MAX_KEY_BYTES,
        private=True,
    )
    try:
        key = serialization.load_pem_private_key(encoded, password=None)
    except (TypeError, ValueError) as exc:
        raise ReleaseVerificationError("release signing private key 格式无效") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ReleaseVerificationError("release signing private key 必须是 Ed25519")
    return key


def load_public_verification_key(path: str | Path) -> Ed25519PublicKey:
    encoded = _read_bounded_regular_file(
        path,
        label="release verification public key",
        max_bytes=MAX_KEY_BYTES,
    )
    try:
        key = serialization.load_pem_public_key(encoded)
    except (TypeError, ValueError) as exc:
        raise ReleaseVerificationError("release verification public key 格式无效") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ReleaseVerificationError("release verification public key 必须是 Ed25519")
    return key


def _validate_source_revision(value: str) -> str:
    if not isinstance(value, str) or SOURCE_REVISION.fullmatch(value) is None:
        raise ReleaseVerificationError("source revision 必须是完整的 40 或 64 位小写十六进制值")
    return value


def validate_immutable_image(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 512 or value != value.strip():
        raise ReleaseVerificationError("release image 引用无效")
    name, separator, digest = value.rpartition("@")
    if not separator or FULL_DIGEST.fullmatch(digest) is None:
        raise ReleaseVerificationError("release image 必须使用完整 sha256 digest")
    if (
        not name
        or "://" in name
        or name.startswith(("/", "."))
        or name.endswith("/")
        or "//" in name
        or name.startswith("reportflow.invalid/")
    ):
        raise ReleaseVerificationError("release image repository 无效")
    segments = name.split("/")
    registry = segments[0]
    if (
        len(segments) < 2
        or REGISTRY_SEGMENT.fullmatch(registry) is None
        or not ("." in registry or ":" in registry or registry == "localhost")
    ):
        raise ReleaseVerificationError("release image 必须包含显式 registry")
    if ":" in registry and int(registry.rsplit(":", 1)[1]) > 65535:
        raise ReleaseVerificationError("release image registry 端口无效")
    if any(REPOSITORY_SEGMENT.fullmatch(segment) is None for segment in segments[1:]):
        raise ReleaseVerificationError("release image repository 无效或包含可变 tag")
    return name, digest


def _load_json_document(encoded: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseVerificationError(f"{label} 不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise ReleaseVerificationError(f"{label} 必须是 JSON object")
    return value


def _read_sbom(path: str | Path) -> tuple[bytes, dict[str, Any]]:
    encoded = _read_bounded_regular_file(
        path,
        label="CycloneDX SBOM",
        max_bytes=MAX_SBOM_BYTES,
    )
    value = _load_json_document(encoded, "CycloneDX SBOM")
    if value.get("bomFormat") != "CycloneDX":
        raise ReleaseVerificationError("SBOM bomFormat 必须是 CycloneDX")
    if not isinstance(value.get("specVersion"), str) or not value["specVersion"]:
        raise ReleaseVerificationError("SBOM 缺少 specVersion")
    if not isinstance(value.get("components"), list) or not value["components"]:
        raise ReleaseVerificationError("SBOM 必须包含非空 components")
    return encoded, value


def _source_manifest_files() -> tuple[Path, ...]:
    paths = tuple(sorted(BASE_MANIFEST_ROOT.glob("*.yaml")))
    if not paths:
        raise ReleaseVerificationError("Kubernetes base manifests 不存在")
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ReleaseVerificationError("Kubernetes base manifest 必须是普通文件")
    missing = set(WORKLOADS) - {path.name for path in paths}
    if missing:
        raise ReleaseVerificationError(f"Kubernetes workload manifest 缺失: {sorted(missing)[0]}")
    return paths


def _release_annotations(source_revision: str, digest: str, key_id: str) -> dict[str, str]:
    return {
        "reportflow.io/source-revision": source_revision,
        "reportflow.io/image-digest": digest,
        "reportflow.io/release-key-id": key_id,
    }


def _verify_workload_secret_boundary(
    filename: str,
    container: dict[str, Any],
) -> None:
    expected_secret = WORKLOAD_SECRET_BOUNDARIES[filename]
    secret_names = {
        item.get("secretRef", {}).get("name")
        for item in container.get("envFrom", [])
        if isinstance(item, dict) and isinstance(item.get("secretRef"), dict)
    }
    secret_names.update(
        item.get("valueFrom", {}).get("secretKeyRef", {}).get("name")
        for item in container.get("env", [])
        if isinstance(item, dict)
        and isinstance(item.get("valueFrom"), dict)
        and isinstance(item["valueFrom"].get("secretKeyRef"), dict)
    )
    secret_names.discard(None)
    if secret_names != {expected_secret}:
        raise ReleaseVerificationError(
            f"{filename} database credential boundary 无效"
        )
    if filename == "migration-job.yaml" and container.get("command") != [
        "python",
        "scripts/migrate_database.py",
    ]:
        raise ReleaseVerificationError("migration workload 未重放数据库授权策略")


def _render_workload(
    path: Path,
    encoded: bytes,
    image: str,
    source_revision: str,
    digest: str,
    key_id: str,
) -> bytes:
    try:
        documents = list(yaml.safe_load_all(encoded.decode("utf-8")))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReleaseVerificationError(f"{path.name} YAML 无效") from exc
    if len(documents) != 1 or not isinstance(documents[0], dict):
        raise ReleaseVerificationError(f"{path.name} 必须只包含一个 Kubernetes object")
    document = documents[0]
    expected_kind, expected_name, expected_container = WORKLOADS[path.name]
    metadata = document.get("metadata")
    if (
        document.get("kind") != expected_kind
        or not isinstance(metadata, dict)
        or metadata.get("name") != expected_name
    ):
        raise ReleaseVerificationError(f"{path.name} workload identity 无效")
    template = document.get("spec", {}).get("template")
    if not isinstance(template, dict):
        raise ReleaseVerificationError(f"{path.name} 缺少 Pod template")
    pod_spec = template.get("spec")
    if not isinstance(pod_spec, dict) or not isinstance(pod_spec.get("containers"), list):
        raise ReleaseVerificationError(f"{path.name} 缺少 containers")
    matches = [
        container
        for container in pod_spec["containers"]
        if isinstance(container, dict) and container.get("name") == expected_container
    ]
    if len(matches) != 1 or matches[0].get("image") != PLACEHOLDER_IMAGE:
        raise ReleaseVerificationError(f"{path.name} 必须使用不可发布的基线占位镜像")
    _verify_workload_secret_boundary(path.name, matches[0])
    matches[0]["image"] = image
    annotations = _release_annotations(source_revision, digest, key_id)
    metadata.setdefault("annotations", {}).update(annotations)
    template.setdefault("metadata", {}).setdefault("annotations", {}).update(annotations)
    if expected_kind == "Job":
        metadata["name"] = f"{expected_name}-{source_revision[:12]}"
    return yaml.safe_dump(
        document,
        allow_unicode=True,
        sort_keys=False,
    ).encode("utf-8")


def _sign_payload(
    payload: dict[str, Any],
    signing_key: Ed25519PrivateKey,
    key_id: str,
) -> dict[str, Any]:
    if not isinstance(signing_key, Ed25519PrivateKey):
        raise ReleaseVerificationError("release signing key 必须是 Ed25519")
    signed = dict(payload)
    signed["signature"] = {
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": _validate_key_id(key_id),
        "value": base64.b64encode(signing_key.sign(_canonical_bytes(payload))).decode("ascii"),
    }
    return signed


def _verify_signature(
    bundle: dict[str, Any],
    verification_key: Ed25519PublicKey,
    expected_key_id: str,
) -> dict[str, Any]:
    if not isinstance(verification_key, Ed25519PublicKey):
        raise ReleaseVerificationError("release verification key 必须是 Ed25519")
    signature = bundle.get("signature")
    if not isinstance(signature, dict) or set(signature) != {"algorithm", "key_id", "value"}:
        raise ReleaseVerificationError("release bundle 缺少有效签名")
    if signature.get("algorithm") != SIGNATURE_ALGORITHM:
        raise ReleaseVerificationError("release bundle 签名算法无效")
    key_id = _validate_key_id(expected_key_id)
    if signature.get("key_id") != key_id:
        raise ReleaseVerificationError("release bundle signing key ID 不匹配")
    encoded_signature = signature.get("value")
    if not isinstance(encoded_signature, str):
        raise ReleaseVerificationError("release bundle 签名编码无效")
    try:
        decoded_signature = base64.b64decode(encoded_signature, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ReleaseVerificationError("release bundle 签名编码无效") from exc
    if len(decoded_signature) != 64:
        raise ReleaseVerificationError("release bundle 签名长度无效")
    payload = dict(bundle)
    payload.pop("signature", None)
    try:
        verification_key.verify(decoded_signature, _canonical_bytes(payload))
    except InvalidSignature as exc:
        raise ReleaseVerificationError("release bundle 签名验证失败") from exc
    if payload.get("format") != BUNDLE_FORMAT:
        raise ReleaseVerificationError("release bundle 格式无效")
    return payload


def _write_new_file(path: Path, encoded: bytes, mode: int) -> None:
    if path.is_symlink() or path.exists():
        raise ReleaseVerificationError(f"release 输出文件已存在: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, mode)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)


def _hash_entry(relative_path: str, encoded: bytes) -> dict[str, Any]:
    return {
        "path": relative_path,
        "size_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def create_release_bundle(
    *,
    image: str,
    sbom_path: str | Path,
    source_revision: str,
    output: str | Path,
    signing_key: Ed25519PrivateKey,
    key_id: str,
) -> Path:
    _image_name, digest = validate_immutable_image(image)
    source_revision = _validate_source_revision(source_revision)
    key_id = _validate_key_id(key_id)
    sbom_encoded, sbom = _read_sbom(sbom_path)

    rendered: dict[str, bytes] = {}
    for source_path in _source_manifest_files():
        encoded = _read_bounded_regular_file(
            source_path,
            label=f"Kubernetes manifest {source_path.name}",
            max_bytes=MAX_MANIFEST_BYTES,
        )
        if source_path.name in WORKLOADS:
            encoded = _render_workload(
                source_path,
                encoded,
                image,
                source_revision,
                digest,
                key_id,
            )
        rendered[source_path.name] = encoded

    manifest_entries = [
        _hash_entry(f"manifests/{name}", encoded)
        for name, encoded in sorted(rendered.items())
    ]
    payload = {
        "format": BUNDLE_FORMAT,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_revision": source_revision,
        "schema_revision": EXPECTED_SCHEMA_REVISION,
        "image": {"reference": image, "digest": digest},
        "sbom": {
            **_hash_entry(SBOM_RELATIVE_PATH, sbom_encoded),
            "bom_format": "CycloneDX",
            "spec_version": sbom["specVersion"],
        },
        "deployment": {"files": manifest_entries},
    }
    bundle = _sign_payload(payload, signing_key, key_id)
    bundle_encoded = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(bundle_encoded) > MAX_BUNDLE_BYTES:
        raise ReleaseVerificationError("release bundle 超过大小限制")

    output_path = Path(output)
    if output_path.is_symlink() or output_path.exists():
        raise ReleaseVerificationError("release 输出目录已存在，拒绝覆盖")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(output_path, mode=0o700)
        os.mkdir(output_path / "manifests", mode=0o700)
        os.mkdir(output_path / "evidence", mode=0o700)
    except OSError as exc:
        raise ReleaseVerificationError("无法创建 release 输出目录") from exc
    for name, encoded in sorted(rendered.items()):
        _write_new_file(output_path / "manifests" / name, encoded, 0o600)
    _write_new_file(output_path / SBOM_RELATIVE_PATH, sbom_encoded, 0o600)
    # The signed bundle is deliberately written last. A partial directory has no trust root.
    _write_new_file(output_path / BUNDLE_RELATIVE_PATH, bundle_encoded, 0o600)
    return output_path


def _validate_hash_entry(value: Any, *, expected_path: str) -> tuple[int, str]:
    if not isinstance(value, dict) or set(value) != {"path", "size_bytes", "sha256"}:
        raise ReleaseVerificationError("release 文件哈希项无效")
    if value.get("path") != expected_path:
        raise ReleaseVerificationError("release 文件路径不匹配")
    size_bytes = value.get("size_bytes")
    digest = value.get("sha256")
    if not isinstance(size_bytes, int) or size_bytes < 0:
        raise ReleaseVerificationError("release 文件大小无效")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ReleaseVerificationError("release 文件哈希无效")
    return size_bytes, digest


def _verify_recorded_file(root: Path, value: Any, *, expected_path: str, max_bytes: int) -> bytes:
    expected_size, expected_digest = _validate_hash_entry(value, expected_path=expected_path)
    encoded = _read_bounded_regular_file(
        root / expected_path,
        label=f"release file {expected_path}",
        max_bytes=max_bytes,
    )
    if len(encoded) != expected_size or hashlib.sha256(encoded).hexdigest() != expected_digest:
        raise ReleaseVerificationError(f"release 文件校验失败: {expected_path}")
    return encoded


def _verify_rendered_workload(
    filename: str,
    encoded: bytes,
    *,
    image: str,
    source_revision: str,
    digest: str,
    key_id: str,
) -> None:
    try:
        documents = list(yaml.safe_load_all(encoded.decode("utf-8")))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReleaseVerificationError(f"rendered {filename} YAML 无效") from exc
    if len(documents) != 1 or not isinstance(documents[0], dict):
        raise ReleaseVerificationError(f"rendered {filename} object 无效")
    document = documents[0]
    expected_kind, base_name, expected_container = WORKLOADS[filename]
    expected_name = (
        f"{base_name}-{source_revision[:12]}" if expected_kind == "Job" else base_name
    )
    metadata = document.get("metadata")
    template = document.get("spec", {}).get("template")
    if (
        document.get("kind") != expected_kind
        or not isinstance(metadata, dict)
        or metadata.get("name") != expected_name
        or not isinstance(template, dict)
    ):
        raise ReleaseVerificationError(f"rendered {filename} workload identity 无效")
    expected_annotations = _release_annotations(source_revision, digest, key_id)
    for annotations in (
        metadata.get("annotations"),
        template.get("metadata", {}).get("annotations"),
    ):
        if not isinstance(annotations, dict) or any(
            annotations.get(name) != value for name, value in expected_annotations.items()
        ):
            raise ReleaseVerificationError(f"rendered {filename} release annotations 无效")
    pod_spec = template.get("spec")
    if not isinstance(pod_spec, dict):
        raise ReleaseVerificationError(f"rendered {filename} 缺少 Pod spec")
    all_containers = list(pod_spec.get("initContainers") or []) + list(
        pod_spec.get("containers") or []
    )
    matches = [
        container
        for container in all_containers
        if isinstance(container, dict) and container.get("name") == expected_container
    ]
    if len(matches) != 1 or matches[0].get("image") != image:
        raise ReleaseVerificationError(f"rendered {filename} image digest 不匹配")
    _verify_workload_secret_boundary(filename, matches[0])
    for container in all_containers:
        if not isinstance(container, dict):
            raise ReleaseVerificationError(f"rendered {filename} container 无效")
        container_image = container.get("image")
        if not isinstance(container_image, str) or "@sha256:" not in container_image:
            raise ReleaseVerificationError(f"rendered {filename} 包含可变容器镜像")


def verify_release_bundle(
    *,
    release_root: str | Path,
    expected_image: str,
    expected_source_revision: str,
    expected_schema_revision: str,
    verification_key: Ed25519PublicKey,
    expected_key_id: str,
) -> dict[str, Any]:
    root = Path(release_root)
    if root.is_symlink() or not root.is_dir():
        raise ReleaseVerificationError("release root 必须是非符号链接目录")
    expected_image_name, expected_digest = validate_immutable_image(expected_image)
    del expected_image_name
    expected_source_revision = _validate_source_revision(expected_source_revision)
    expected_key_id = _validate_key_id(expected_key_id)
    bundle_encoded = _read_bounded_regular_file(
        root / BUNDLE_RELATIVE_PATH,
        label="release bundle",
        max_bytes=MAX_BUNDLE_BYTES,
    )
    bundle = _load_json_document(bundle_encoded, "release bundle")
    payload = _verify_signature(bundle, verification_key, expected_key_id)
    if set(payload) != {
        "format",
        "created_at",
        "source_revision",
        "schema_revision",
        "image",
        "sbom",
        "deployment",
    }:
        raise ReleaseVerificationError("release bundle 字段集合无效")
    try:
        created_at = datetime.fromisoformat(payload["created_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ReleaseVerificationError("release bundle created_at 无效") from exc
    if created_at.tzinfo is None:
        raise ReleaseVerificationError("release bundle created_at 必须带时区")
    if payload.get("source_revision") != expected_source_revision:
        raise ReleaseVerificationError("release source revision 不匹配")
    if payload.get("schema_revision") != expected_schema_revision:
        raise ReleaseVerificationError("release schema revision 不匹配")
    image_meta = payload.get("image")
    if not isinstance(image_meta, dict) or set(image_meta) != {"reference", "digest"}:
        raise ReleaseVerificationError("release image metadata 无效")
    if image_meta.get("reference") != expected_image or image_meta.get("digest") != expected_digest:
        raise ReleaseVerificationError("release image digest 不匹配")

    sbom_meta = payload.get("sbom")
    if not isinstance(sbom_meta, dict) or set(sbom_meta) != {
        "path",
        "size_bytes",
        "sha256",
        "bom_format",
        "spec_version",
    }:
        raise ReleaseVerificationError("release SBOM metadata 无效")
    sbom_hash_meta = {
        name: sbom_meta[name] for name in ("path", "size_bytes", "sha256")
    }
    sbom_encoded = _verify_recorded_file(
        root,
        sbom_hash_meta,
        expected_path=SBOM_RELATIVE_PATH,
        max_bytes=MAX_SBOM_BYTES,
    )
    sbom = _load_json_document(sbom_encoded, "CycloneDX SBOM")
    if (
        sbom_meta.get("bom_format") != "CycloneDX"
        or sbom.get("bomFormat") != "CycloneDX"
        or sbom_meta.get("spec_version") != sbom.get("specVersion")
        or not isinstance(sbom.get("components"), list)
        or not sbom["components"]
    ):
        raise ReleaseVerificationError("release SBOM 内容与签名元数据不匹配")

    deployment = payload.get("deployment")
    files = deployment.get("files") if isinstance(deployment, dict) else None
    source_names = {path.name for path in _source_manifest_files()}
    expected_paths = {f"manifests/{name}" for name in source_names}
    if not isinstance(files, list) or len(files) != len(expected_paths):
        raise ReleaseVerificationError("release deployment 文件清单无效")
    by_path: dict[str, dict[str, Any]] = {}
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ReleaseVerificationError("release deployment 文件项无效")
        if entry["path"] in by_path:
            raise ReleaseVerificationError("release deployment 包含重复文件")
        by_path[entry["path"]] = entry
    if set(by_path) != expected_paths:
        raise ReleaseVerificationError("release deployment 文件集合不匹配")
    for relative_path in sorted(expected_paths):
        encoded = _verify_recorded_file(
            root,
            by_path[relative_path],
            expected_path=relative_path,
            max_bytes=MAX_MANIFEST_BYTES,
        )
        filename = Path(relative_path).name
        if PLACEHOLDER_IMAGE.encode() in encoded:
            raise ReleaseVerificationError("release deployment 仍包含占位镜像")
        if filename in WORKLOADS:
            _verify_rendered_workload(
                filename,
                encoded,
                image=expected_image,
                source_revision=expected_source_revision,
                digest=expected_digest,
                key_id=expected_key_id,
            )

    expected_files = expected_paths | {SBOM_RELATIVE_PATH, BUNDLE_RELATIVE_PATH}
    actual_files: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ReleaseVerificationError("release bundle 包含符号链接")
        if path.is_file():
            actual_files.add(path.relative_to(root).as_posix())
    if actual_files != expected_files:
        raise ReleaseVerificationError("release bundle 包含未签名或缺失文件")
    return payload


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--image", required=True)
    create.add_argument("--sbom", required=True)
    create.add_argument("--source-revision", required=True)
    create.add_argument("--output", required=True)
    create.add_argument("--private-key-file", required=True)
    create.add_argument("--key-id", required=True)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--release-root", required=True)
    verify.add_argument("--expected-image", required=True)
    verify.add_argument("--expected-source-revision", required=True)
    verify.add_argument(
        "--expected-schema-revision",
        default=EXPECTED_SCHEMA_REVISION,
    )
    verify.add_argument("--public-key-file", required=True)
    verify.add_argument("--expected-key-id", required=True)

    args = parser.parse_args()
    if args.command == "create":
        output = create_release_bundle(
            image=args.image,
            sbom_path=args.sbom,
            source_revision=args.source_revision,
            output=args.output,
            signing_key=load_private_signing_key(args.private_key_file),
            key_id=args.key_id,
        )
        print(f"RELEASE_BUNDLE_CREATED output={output.resolve()}")
        return 0
    payload = verify_release_bundle(
        release_root=args.release_root,
        expected_image=args.expected_image,
        expected_source_revision=args.expected_source_revision,
        expected_schema_revision=args.expected_schema_revision,
        verification_key=load_public_verification_key(args.public_key_file),
        expected_key_id=args.expected_key_id,
    )
    print(
        "RELEASE_BUNDLE_VERIFY_OK "
        f"image={payload['image']['reference']} source={payload['source_revision']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except ReleaseVerificationError as exc:
        raise SystemExit(f"RELEASE_BUNDLE_VERIFY_FAILED: {exc}")
