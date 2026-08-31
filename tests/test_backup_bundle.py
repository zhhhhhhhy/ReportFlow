from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.backup_bundle import (
    create_bundle,
    load_private_signing_key,
    load_public_verification_key,
    verify_bundle,
)
from scripts.recovery_manifest import RecoveryVerificationError


@pytest.fixture
def signing_keys():
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def _create_fixture(tmp_path, private_key):
    objects = tmp_path / "objects"
    objects.mkdir()
    (objects / "tenant-a").mkdir()
    (objects / "tenant-a" / "artifact.docx").write_bytes(b"artifact")
    database_dump = tmp_path / "reportflow.dump"
    database_dump.write_bytes(b"database snapshot")
    bundle = tmp_path / "backup.bundle.json"
    create_bundle(
        database_dump,
        objects,
        "0008_job_leases",
        bundle,
        signing_key=private_key,
        key_id="backup-2026-q3",
    )
    return objects, database_dump, bundle


def test_backup_bundle_binds_database_dump_and_object_manifest(tmp_path, signing_keys):
    private_key, public_key = signing_keys
    objects, database_dump, bundle = _create_fixture(tmp_path, private_key)

    assert bundle.stat().st_mode & 0o777 == 0o600
    assert verify_bundle(
        database_dump,
        objects,
        bundle,
        "0008_job_leases",
        verification_key=public_key,
        expected_key_id="backup-2026-q3",
    ) == 1

    database_dump.write_bytes(b"tampered database snapshot")
    with pytest.raises(RecoveryVerificationError, match="database dump 校验失败"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            "0008_job_leases",
            verification_key=public_key,
            expected_key_id="backup-2026-q3",
        )


def test_backup_bundle_rejects_extra_objects_revision_and_signed_payload_tampering(
    tmp_path,
    signing_keys,
):
    private_key, public_key = signing_keys
    objects, database_dump, bundle = _create_fixture(tmp_path, private_key)

    (objects / "unexpected.bin").write_bytes(b"extra")
    with pytest.raises(RecoveryVerificationError, match="未列入 manifest"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            "0008_job_leases",
            verification_key=public_key,
            expected_key_id="backup-2026-q3",
        )

    (objects / "unexpected.bin").unlink()
    with pytest.raises(RecoveryVerificationError, match="schema revision"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            "0007_security_events",
            verification_key=public_key,
            expected_key_id="backup-2026-q3",
        )

    raw = json.loads(bundle.read_text(encoding="utf-8"))
    raw["schema_revision"] = "0006_image_assets"
    bundle.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RecoveryVerificationError, match="签名验证失败"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            verification_key=public_key,
            expected_key_id="backup-2026-q3",
        )


def test_backup_bundle_rejects_wrong_key_key_id_and_unsigned_bundle(tmp_path, signing_keys):
    private_key, public_key = signing_keys
    objects, database_dump, bundle = _create_fixture(tmp_path, private_key)

    with pytest.raises(RecoveryVerificationError, match="签名验证失败"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            verification_key=Ed25519PrivateKey.generate().public_key(),
            expected_key_id="backup-2026-q3",
        )
    with pytest.raises(RecoveryVerificationError, match="key ID 不匹配"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            verification_key=public_key,
            expected_key_id="backup-2026-q4",
        )

    raw = json.loads(bundle.read_text(encoding="utf-8"))
    raw["format"] = "reportflow-backup-bundle-v1"
    raw.pop("signature")
    bundle.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RecoveryVerificationError, match="缺少有效签名"):
        verify_bundle(
            database_dump,
            objects,
            bundle,
            verification_key=public_key,
            expected_key_id="backup-2026-q3",
        )


def test_backup_bundle_refuses_to_overwrite_existing_output(tmp_path, signing_keys):
    private_key, _ = signing_keys
    objects, database_dump, bundle = _create_fixture(tmp_path, private_key)

    with pytest.raises(RecoveryVerificationError, match="拒绝覆盖"):
        create_bundle(
            database_dump,
            objects,
            "0008_job_leases",
            bundle,
            signing_key=private_key,
            key_id="backup-2026-q3",
        )


def test_backup_key_loaders_enforce_ed25519_permissions_and_no_symlinks(
    tmp_path,
    signing_keys,
):
    private_key, public_key = signing_keys
    private_path = tmp_path / "backup-private.pem"
    public_path = tmp_path / "backup-public.pem"
    private_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private_path.chmod(0o600)
    public_path.write_bytes(
        public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )

    assert isinstance(load_private_signing_key(private_path), Ed25519PrivateKey)
    assert load_public_verification_key(public_path).public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ) == public_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )

    private_path.chmod(0o640)
    with pytest.raises(RecoveryVerificationError, match="权限"):
        load_private_signing_key(private_path)

    private_path.chmod(0o600)
    link = tmp_path / "linked-private.pem"
    try:
        link.symlink_to(private_path)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持符号链接")
    with pytest.raises(RecoveryVerificationError, match="符号链接"):
        load_private_signing_key(link)



def test_backup_bundle_cli_signed_round_trip(tmp_path, signing_keys):
    private_key, public_key = signing_keys
    private_path = tmp_path / "backup-private.pem"
    public_path = tmp_path / "backup-public.pem"
    private_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private_path.chmod(0o600)
    public_path.write_bytes(
        public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    objects = tmp_path / "objects"
    objects.mkdir()
    (objects / "artifact.docx").write_bytes(b"artifact")
    database_dump = tmp_path / "reportflow.dump"
    database_dump.write_bytes(b"database snapshot")
    bundle = tmp_path / "reportflow-backup.bundle.json"
    script = Path(__file__).parents[1] / "scripts" / "backup_bundle.py"

    created = subprocess.run(
        [
            sys.executable,
            str(script),
            "create",
            "--database-dump",
            str(database_dump),
            "--objects-root",
            str(objects),
            "--schema-revision",
            "0008_job_leases",
            "--output",
            str(bundle),
            "--private-key-file",
            str(private_path),
            "--key-id",
            "backup-2026-q3",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr
    assert created.stdout.startswith("BACKUP_BUNDLE_CREATED output=")

    verified = subprocess.run(
        [
            sys.executable,
            str(script),
            "verify",
            "--database-dump",
            str(database_dump),
            "--objects-root",
            str(objects),
            "--bundle",
            str(bundle),
            "--expected-revision",
            "0008_job_leases",
            "--public-key-file",
            str(public_path),
            "--expected-key-id",
            "backup-2026-q3",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr
    assert verified.stdout.strip() == (
        "BACKUP_BUNDLE_VERIFY_OK schema=0008_job_leases objects=1"
    )

def test_backup_database_never_puts_password_in_pg_dump_argv(monkeypatch, tmp_path):
    from scripts.backup_database import run_backup

    captured = {}

    def fake_run(args, env, check):
        captured.update(args=args, env=env, check=check)
        (tmp_path / "reportflow.dump").write_bytes(b"dump")

    monkeypatch.setattr("scripts.backup_database.subprocess.run", fake_run)
    output = run_backup(
        "postgresql+asyncpg://report-user:secret-value@db.example:5432/reportflow?ssl=verify-full",
        tmp_path / "reportflow.dump",
    )
    assert output.stat().st_mode & 0o777 == 0o600
    assert "secret-value" not in captured["args"]
    assert captured["env"]["PGPASSWORD"] == "secret-value"
    assert captured["env"]["PGSSLMODE"] == "verify-full"
    assert captured["check"] is True


def test_backup_database_rejects_unsupported_connection_options():
    from scripts.backup_database import BackupCommandError, _connection_args

    with pytest.raises(BackupCommandError, match="不支持"):
        _connection_args(
            "postgresql+asyncpg://user:pass@db.example/reportflow?sslrootcert=/secret/ca.pem",
            Path("/tmp/reportflow.dump"),
        )
    with pytest.raises(BackupCommandError, match="同时配置"):
        _connection_args(
            "postgresql+asyncpg://user:pass@db.example/reportflow?ssl=verify-full&sslmode=require",
            Path("/tmp/reportflow.dump"),
        )
