from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from reportflow.db import EXPECTED_SCHEMA_REVISION
from scripts.release_bundle import (
    PLACEHOLDER_IMAGE,
    ReleaseVerificationError,
    create_release_bundle,
    load_private_signing_key,
    load_public_verification_key,
    validate_immutable_image,
    verify_release_bundle,
)


IMAGE = "registry.example.com/reportflow/reportflow@sha256:" + "a" * 64
SOURCE_REVISION = "b" * 40
KEY_ID = "release-2026-q3"


@pytest.fixture
def signing_keys():
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def write_sbom(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.6",
                "serialNumber": "urn:uuid:00000000-0000-4000-8000-000000000001",
                "version": 1,
                "components": [
                    {
                        "type": "application",
                        "name": "reportflow",
                        "version": "0.1.0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def create_fixture(tmp_path: Path, private_key: Ed25519PrivateKey) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    sbom = tmp_path / "reportflow-sbom.cdx.json"
    write_sbom(sbom)
    output = tmp_path / "release"
    create_release_bundle(
        image=IMAGE,
        sbom_path=sbom,
        source_revision=SOURCE_REVISION,
        output=output,
        signing_key=private_key,
        key_id=KEY_ID,
    )
    return output


def verify_fixture(output: Path, public_key):
    return verify_release_bundle(
        release_root=output,
        expected_image=IMAGE,
        expected_source_revision=SOURCE_REVISION,
        expected_schema_revision=EXPECTED_SCHEMA_REVISION,
        verification_key=public_key,
        expected_key_id=KEY_ID,
    )


def test_release_bundle_binds_digest_sbom_source_schema_and_manifests(
    tmp_path,
    signing_keys,
):
    private_key, public_key = signing_keys
    output = create_fixture(tmp_path, private_key)

    payload = verify_fixture(output, public_key)

    assert payload["image"] == {
        "reference": IMAGE,
        "digest": "sha256:" + "a" * 64,
    }
    assert payload["source_revision"] == SOURCE_REVISION
    assert payload["schema_revision"] == EXPECTED_SCHEMA_REVISION
    assert output.stat().st_mode & 0o777 == 0o700
    assert (output / "release.bundle.json").stat().st_mode & 0o777 == 0o600

    expected_workloads = {
        "api-deployment.yaml": "reportflow-api",
        "worker-deployment.yaml": "reportflow-worker",
        "migration-job.yaml": f"reportflow-migrate-{SOURCE_REVISION[:12]}",
        "preflight-job.yaml": f"reportflow-preflight-{SOURCE_REVISION[:12]}",
    }
    for filename, expected_name in expected_workloads.items():
        encoded = (output / "manifests" / filename).read_bytes()
        assert PLACEHOLDER_IMAGE.encode() not in encoded
        document = yaml.safe_load(encoded)
        assert document["metadata"]["name"] == expected_name
        container = document["spec"]["template"]["spec"]["containers"][0]
        assert container["image"] == IMAGE
        expected_secret = (
            "reportflow-migration"
            if filename == "migration-job.yaml"
            else "reportflow-runtime"
        )
        assert {
            item["secretRef"]["name"]
            for item in container["envFrom"]
            if "secretRef" in item
        } == {expected_secret}
        assert document["metadata"]["annotations"][
            "reportflow.io/source-revision"
        ] == SOURCE_REVISION


def test_release_bundle_rejects_manifest_sbom_and_extra_file_tampering(
    tmp_path,
    signing_keys,
):
    private_key, public_key = signing_keys

    manifest_release = create_fixture(tmp_path / "manifest", private_key)
    manifest = manifest_release / "manifests" / "api-deployment.yaml"
    manifest.write_bytes(manifest.read_bytes() + b"\n# tampered\n")
    with pytest.raises(ReleaseVerificationError, match="文件校验失败"):
        verify_fixture(manifest_release, public_key)

    sbom_release = create_fixture(tmp_path / "sbom", private_key)
    sbom = sbom_release / "evidence" / "reportflow-sbom.cdx.json"
    sbom.write_bytes(sbom.read_bytes() + b" ")
    with pytest.raises(ReleaseVerificationError, match="文件校验失败"):
        verify_fixture(sbom_release, public_key)

    extra_release = create_fixture(tmp_path / "extra", private_key)
    (extra_release / "untrusted.txt").write_text("not signed", encoding="utf-8")
    with pytest.raises(ReleaseVerificationError, match="未签名或缺失文件"):
        verify_fixture(extra_release, public_key)


def test_release_bundle_rejects_wrong_key_key_id_and_signed_payload_tampering(
    tmp_path,
    signing_keys,
):
    private_key, public_key = signing_keys
    output = create_fixture(tmp_path, private_key)

    with pytest.raises(ReleaseVerificationError, match="签名验证失败"):
        verify_release_bundle(
            release_root=output,
            expected_image=IMAGE,
            expected_source_revision=SOURCE_REVISION,
            expected_schema_revision=EXPECTED_SCHEMA_REVISION,
            verification_key=Ed25519PrivateKey.generate().public_key(),
            expected_key_id=KEY_ID,
        )
    with pytest.raises(ReleaseVerificationError, match="key ID 不匹配"):
        verify_release_bundle(
            release_root=output,
            expected_image=IMAGE,
            expected_source_revision=SOURCE_REVISION,
            expected_schema_revision=EXPECTED_SCHEMA_REVISION,
            verification_key=public_key,
            expected_key_id="release-2026-q4",
        )

    bundle_path = output / "release.bundle.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    bundle["source_revision"] = "c" * 40
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    with pytest.raises(ReleaseVerificationError, match="签名验证失败"):
        verify_fixture(output, public_key)


def test_release_bundle_rejects_mutable_or_ambiguous_inputs_and_overwrite(
    tmp_path,
    signing_keys,
):
    private_key, _ = signing_keys
    sbom = tmp_path / "sbom.json"
    write_sbom(sbom)
    digest = "sha256:" + "a" * 64

    for image in (
        "registry.example.com/reportflow/reportflow:latest",
        f"registry.example.com/reportflow/reportflow:1.0@{digest}",
        f"reportflow@{digest}",
        f"organization/reportflow@{digest}",
        f"registry.example.com:70000/reportflow@{digest}",
        PLACEHOLDER_IMAGE,
    ):
        with pytest.raises(ReleaseVerificationError):
            validate_immutable_image(image)

    with pytest.raises(ReleaseVerificationError, match="source revision"):
        create_release_bundle(
            image=IMAGE,
            sbom_path=sbom,
            source_revision="short",
            output=tmp_path / "invalid",
            signing_key=private_key,
            key_id=KEY_ID,
        )

    output = create_fixture(tmp_path / "first", private_key)
    with pytest.raises(ReleaseVerificationError, match="拒绝覆盖"):
        create_release_bundle(
            image=IMAGE,
            sbom_path=sbom,
            source_revision=SOURCE_REVISION,
            output=output,
            signing_key=private_key,
            key_id=KEY_ID,
        )


def test_release_key_loaders_and_cli_round_trip(tmp_path, signing_keys):
    private_key, public_key = signing_keys
    private_path = tmp_path / "release-private.pem"
    public_path = tmp_path / "release-public.pem"
    private_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_path.write_bytes(
        public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    private_path.chmod(0o644)
    with pytest.raises(ReleaseVerificationError, match="权限"):
        load_private_signing_key(private_path)
    private_path.chmod(0o600)
    assert load_private_signing_key(private_path)
    assert load_public_verification_key(public_path)
    if hasattr(os, "symlink"):
        symlink = tmp_path / "public-link.pem"
        symlink.symlink_to(public_path)
        with pytest.raises(ReleaseVerificationError, match="符号链接"):
            load_public_verification_key(symlink)

    sbom = tmp_path / "sbom.json"
    write_sbom(sbom)
    release = tmp_path / "cli-release"
    script = Path(__file__).parents[1] / "scripts" / "release_bundle.py"
    created = subprocess.run(
        [
            sys.executable,
            str(script),
            "create",
            "--image",
            IMAGE,
            "--sbom",
            str(sbom),
            "--source-revision",
            SOURCE_REVISION,
            "--output",
            str(release),
            "--private-key-file",
            str(private_path),
            "--key-id",
            KEY_ID,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "RELEASE_BUNDLE_CREATED" in created.stdout
    verified = subprocess.run(
        [
            sys.executable,
            str(script),
            "verify",
            "--release-root",
            str(release),
            "--expected-image",
            IMAGE,
            "--expected-source-revision",
            SOURCE_REVISION,
            "--public-key-file",
            str(public_path),
            "--expected-key-id",
            KEY_ID,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "RELEASE_BUNDLE_VERIFY_OK" in verified.stdout
