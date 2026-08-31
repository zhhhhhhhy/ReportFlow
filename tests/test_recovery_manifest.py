from __future__ import annotations

import json

import pytest

from scripts.recovery_manifest import (
    RecoveryVerificationError,
    build_manifest,
    verify_manifest,
    write_manifest,
)


def test_recovery_manifest_round_trip(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "artifact.docx").write_bytes(b"artifact")
    nested = source / "nested"
    nested.mkdir()
    (nested / "metadata.json").write_text("{}", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"

    write_manifest(source, "0003_artifact_lifecycle", manifest_path)
    restored = tmp_path / "restored"
    restored.mkdir()
    (restored / "artifact.docx").write_bytes(b"artifact")
    (restored / "nested").mkdir()
    (restored / "nested" / "metadata.json").write_text("{}", encoding="utf-8")

    assert verify_manifest(
        restored,
        manifest_path,
        expected_revision="0003_artifact_lifecycle",
    ) == 2


def test_recovery_manifest_detects_tampering_and_revision_mismatch(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "artifact.docx").write_bytes(b"artifact")
    manifest = build_manifest(source, "0003_artifact_lifecycle")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (source / "artifact.docx").write_bytes(b"tampered")

    with pytest.raises(RecoveryVerificationError, match="校验失败"):
        verify_manifest(source, manifest_path, expected_revision="0003_artifact_lifecycle")
    with pytest.raises(RecoveryVerificationError, match="不匹配"):
        verify_manifest(source, manifest_path, expected_revision="0002_job_outbox")



def test_recovery_manifest_rejects_extra_objects(tmp_path):
    root = tmp_path / "restored"
    root.mkdir()
    (root / "known.bin").write_bytes(b"known")
    manifest_path = tmp_path / "manifest.json"
    write_manifest(root, "0004_template_lifecycle", manifest_path)
    (root / "unexpected.bin").write_bytes(b"unexpected")

    with pytest.raises(RecoveryVerificationError, match="未列入 manifest"):
        verify_manifest(root, manifest_path, expected_revision="0004_template_lifecycle")


def test_recovery_manifest_rejects_symlink_objects(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    link = root / "linked.bin"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持符号链接")

    with pytest.raises(RecoveryVerificationError, match="符号链接"):
        build_manifest(root, "0004_template_lifecycle")
