from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_supply_chain import (
    KUBERNETES_PLACEHOLDER_IMAGE,
    validate_atomic_audit_contract,
    validate_database_secret_isolation,
    validate_dependency_install_contract,
    validate_github_action_pins,
    validate_images,
    validate_kubernetes_release_images,
    validate_identity_lifecycle_contract,
    validate_job_error_disclosure_contract,
    validate_form_error_disclosure_contract,
    validate_http_error_disclosure_contract,
    validate_typed_control_flow_contract,
    validate_local_api_fail_closed_contract,
)


def test_github_actions_reject_mutable_tag(tmp_path: Path):
    workflow_root = tmp_path / "workflows"
    workflow_root.mkdir()
    (workflow_root / "ci.yml").write_text(
        "steps:\n  - uses: actions/checkout@v7\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="full commit SHA"):
        validate_github_action_pins(workflow_root)


def test_github_actions_accept_commit_pin_and_local_action(tmp_path: Path):
    workflow_root = tmp_path / "workflows"
    workflow_root.mkdir()
    (workflow_root / "ci.yml").write_text(
        "steps:\n"
        "  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "  - uses: ./actions/local-check\n",
        encoding="utf-8",
    )

    validate_github_action_pins(workflow_root)


def test_dependency_install_contract_requires_hashes_and_wheels(tmp_path: Path):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "Dockerfile").write_text(
        "RUN pip install --require-hashes --only-binary=:all: "
        "-r requirements.lock -r requirements-build.lock\n",
        encoding="utf-8",
    )
    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.write_text(
        "- name: Verify wheel-only dependency hash locks\n"
        "  run: python scripts/refresh_dependency_hashes.py\n"
        "- run: python -m pip install --require-hashes --only-binary=:all: "
        "-r requirements.lock -r requirements-test.lock -r requirements-build.lock\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts/refresh_dependency_hashes.py").write_text(
        'PYPI_HOST = "pypi.org"\n'
        'item.get("packagetype") == "bdist_wheel"\n'
        'not item.get("yanked", False)\n'
        "temporary.replace(path)\n"
        "DEPENDENCY_HASH_LOCK_OK\n",
        encoding="utf-8",
    )

    validate_dependency_install_contract(tmp_path)
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace("--require-hashes ", ""),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="CI dependency hash contract"):
        validate_dependency_install_contract(tmp_path)


def test_kubernetes_image_policy_rejects_tags_and_non_placeholder_base(tmp_path: Path):
    manifest = tmp_path / "workload.yaml"
    manifest.write_text("image: registry.example.com/reportflow/reportflow:1.0\n")
    with pytest.raises(SystemExit, match="full digest"):
        validate_images(manifest, require_digest=True)

    manifest.write_text(
        "image: registry.example.com/reportflow/reportflow@sha256:" + "a" * 64 + "\n"
    )
    with pytest.raises(SystemExit, match="no explicit reportflow"):
        validate_images(manifest, require_reportflow=True, require_digest=True)

    manifest.write_text(f"image: {KUBERNETES_PLACEHOLDER_IMAGE}\n")
    validate_images(manifest, require_reportflow=True, require_digest=True)


def test_all_kubernetes_base_workloads_must_share_fail_closed_placeholder(tmp_path: Path):
    base = tmp_path / "deploy" / "kubernetes" / "base"
    base.mkdir(parents=True)
    filenames = (
        "api-deployment.yaml",
        "worker-deployment.yaml",
        "migration-job.yaml",
        "preflight-job.yaml",
    )
    for filename in filenames:
        (base / filename).write_text(f"image: {KUBERNETES_PLACEHOLDER_IMAGE}\n")
    validate_kubernetes_release_images(tmp_path)

    (base / "worker-deployment.yaml").write_text(
        "image: registry.example.com/reportflow/reportflow@sha256:" + "a" * 64 + "\n"
    )
    with pytest.raises(SystemExit, match="fail-closed placeholder"):
        validate_kubernetes_release_images(tmp_path)


def _copy_atomic_audit_sources(target_root: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    for relative in (
        "src/reportflow/repositories.py",
        "src/reportflow/production_api.py",
        "src/reportflow/production_service.py",
        "src/reportflow/generation_worker.py",
        "src/reportflow/artifact_cleanup.py",
    ):
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((source_root / relative).read_text(encoding="utf-8"), encoding="utf-8")


def test_atomic_audit_contract_rejects_unstaged_critical_repository_write(tmp_path: Path):
    _copy_atomic_audit_sources(tmp_path)
    repository_path = tmp_path / "src/reportflow/repositories.py"
    source = repository_path.read_text(encoding="utf-8")
    prefix, suffix = source.split("class TemplateRepository:", 1)
    suffix = suffix.replace("_stage_audit(", "_post_commit_audit(", 1)
    repository_path.write_text(prefix + "class TemplateRepository:" + suffix, encoding="utf-8")

    with pytest.raises(SystemExit, match="critical mutation lacks transaction-staged audit"):
        validate_atomic_audit_contract(tmp_path)


def test_atomic_audit_contract_rejects_critical_best_effort_action(tmp_path: Path):
    _copy_atomic_audit_sources(tmp_path)
    api_path = tmp_path / "src/reportflow/production_api.py"
    source = api_path.read_text(encoding="utf-8")
    source += """
async def regressed_audit(runtime):
    await audit_best_effort(
        runtime,
        action="generation.requested",
    )
"""
    api_path.write_text(source, encoding="utf-8")

    with pytest.raises(SystemExit, match="post-commit best-effort audit"):
        validate_atomic_audit_contract(tmp_path)



def _copy_database_secret_manifests(target_root: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    source_base = source_root / "deploy/kubernetes/base"
    target_base = target_root / "deploy/kubernetes/base"
    target_base.mkdir(parents=True)
    for filename in (
        "api-deployment.yaml",
        "worker-deployment.yaml",
        "migration-job.yaml",
        "preflight-job.yaml",
    ):
        (target_base / filename).write_text(
            (source_base / filename).read_text(encoding="utf-8"),
            encoding="utf-8",
        )


def test_database_secret_isolation_rejects_migration_using_runtime_secret(tmp_path: Path):
    _copy_database_secret_manifests(tmp_path)
    validate_database_secret_isolation(tmp_path)

    migration = tmp_path / "deploy/kubernetes/base/migration-job.yaml"
    source = migration.read_text(encoding="utf-8")
    migration.write_text(
        source.replace("name: reportflow-migration", "name: reportflow-runtime"),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="reportflow-migration"):
        validate_database_secret_isolation(tmp_path)


def test_database_secret_isolation_rejects_runtime_using_migration_secret(tmp_path: Path):
    _copy_database_secret_manifests(tmp_path)
    api = tmp_path / "deploy/kubernetes/base/api-deployment.yaml"
    source = api.read_text(encoding="utf-8")
    api.write_text(
        source.replace("name: reportflow-runtime", "name: reportflow-migration"),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="reportflow-runtime"):
        validate_database_secret_isolation(tmp_path)


def test_local_api_fail_closed_contract_rejects_removed_guard(tmp_path: Path):
    source_root = Path(__file__).resolve().parents[1]
    target = tmp_path / "src/reportflow/api.py"
    target.parent.mkdir(parents=True)
    source = (source_root / "src/reportflow/api.py").read_text(encoding="utf-8")
    target.write_text(source, encoding="utf-8")
    validate_local_api_fail_closed_contract(tmp_path)

    target.write_text(
        source.replace("    _require_local_api_environment()\n", "", 1),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="before initialization"):
        validate_local_api_fail_closed_contract(tmp_path)


def test_identity_lifecycle_contract_rejects_revoke_without_atomic_audit(
    tmp_path: Path,
):
    source_root = Path(__file__).resolve().parents[1]
    target = tmp_path / "scripts/provision_identity.py"
    target.parent.mkdir(parents=True)
    source = (source_root / "scripts/provision_identity.py").read_text(
        encoding="utf-8"
    )
    target.write_text(source, encoding="utf-8")
    validate_identity_lifecycle_contract(tmp_path)

    prefix, suffix = source.split("async def revoke_identity(", 1)
    suffix = suffix.replace("AuditEvent(", "UnauditedEvent(", 1)
    target.write_text(
        prefix + "async def revoke_identity(" + suffix,
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="atomic audit missing"):
        validate_identity_lifecycle_contract(tmp_path)


def _copy_job_error_disclosure_sources(target_root: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    for relative in (
        "src/reportflow/jobs.py",
        "src/reportflow/production_api.py",
        "src/reportflow/generation_worker.py",
    ):
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            (source_root / relative).read_text(encoding="utf-8"),
            encoding="utf-8",
        )


def test_job_error_disclosure_contract_rejects_raw_database_message(
    tmp_path: Path,
):
    _copy_job_error_disclosure_sources(tmp_path)
    validate_job_error_disclosure_contract(tmp_path)

    api_path = tmp_path / "src/reportflow/production_api.py"
    source = api_path.read_text(encoding="utf-8")
    source = source.replace(
        '\"error_message\": error_message',
        '\"error_message\": job.error_message',
        1,
    )
    api_path.write_text(source, encoding="utf-8")
    with pytest.raises(SystemExit, match="persisted internal error"):
        validate_job_error_disclosure_contract(tmp_path)


def test_job_error_disclosure_contract_rejects_outbox_exception_text(
    tmp_path: Path,
):
    _copy_job_error_disclosure_sources(tmp_path)

    worker_path = tmp_path / "src/reportflow/generation_worker.py"
    source = worker_path.read_text(encoding="utf-8")
    source = source.replace(
        'f"{type(exc).__name__}: publish failed"',
        'f"{type(exc).__name__}: {str(exc)}"',
        1,
    )
    worker_path.write_text(source, encoding="utf-8")
    with pytest.raises(SystemExit, match="exposes exception text"):
        validate_job_error_disclosure_contract(tmp_path)

def test_form_error_disclosure_contract_rejects_raw_exception_issues(
    tmp_path: Path,
):
    source_root = Path(__file__).resolve().parents[1]
    for relative in (
        "src/reportflow/errors.py",
        "src/reportflow/validation.py",
        "src/reportflow/production_api.py",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            (source_root / relative).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    validate_form_error_disclosure_contract(tmp_path)

    api_path = tmp_path / "src/reportflow/production_api.py"
    source = api_path.read_text(encoding="utf-8")
    safe_block = """\"issues\": public_form_validation_issues(
                        exc.issues,
                        allowed_field_keys={
                            field.field_key for field in record.form_schema.fields
                        },
                    ),"""
    if source.count(safe_block) != 1:
        raise AssertionError("safe form issue response anchor mismatch")
    api_path.write_text(
        source.replace(safe_block, '\"issues\": exc.issues,', 1),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="not sanitized|exposes internal details"):
        validate_form_error_disclosure_contract(tmp_path)

def test_http_error_disclosure_contract_rejects_exception_detail(
    tmp_path: Path,
):
    source_root = Path(__file__).resolve().parents[1]
    target = tmp_path / "src/reportflow/production_api.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    source = (source_root / "src/reportflow/production_api.py").read_text(
        encoding="utf-8"
    )
    target.write_text(source, encoding="utf-8")
    validate_http_error_disclosure_contract(tmp_path)

    unsafe = source.replace(
        'message = messages.get(status_code, "请求失败")',
        "message = str(exc.detail)",
        1,
    )
    if unsafe == source:
        raise AssertionError("HTTP error message anchor mismatch")
    target.write_text(unsafe, encoding="utf-8")
    with pytest.raises(SystemExit, match="exposes internal detail"):
        validate_http_error_disclosure_contract(tmp_path)


def test_http_error_disclosure_contract_rejects_validation_input(
    tmp_path: Path,
):
    source_root = Path(__file__).resolve().parents[1]
    target = tmp_path / "src/reportflow/production_api.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    source = (source_root / "src/reportflow/production_api.py").read_text(
        encoding="utf-8"
    )
    unsafe = source.replace(
        '\"message\": error.get("msg", "请求参数无效"),',
        '\"message\": error.get("msg", "请求参数无效"),\n                '
        '\"input\": error.get("input"),',
        1,
    )
    if unsafe == source:
        raise AssertionError("request validation issue anchor mismatch")
    target.write_text(unsafe, encoding="utf-8")
    with pytest.raises(SystemExit, match="reflects raw input"):
        validate_http_error_disclosure_contract(tmp_path)

def _copy_typed_control_flow_sources(target_root: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    for relative in (
        "src/reportflow/repositories.py",
        "src/reportflow/production_api.py",
        "src/reportflow/errors.py",
        "src/reportflow/isolated_renderer.py",
        "src/reportflow/generation_worker.py",
    ):
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            (source_root / relative).read_text(encoding="utf-8"),
            encoding="utf-8",
        )


def test_typed_control_flow_contract_rejects_generic_repository_absence(
    tmp_path: Path,
):
    _copy_typed_control_flow_sources(tmp_path)
    validate_typed_control_flow_contract(tmp_path)

    path = tmp_path / "src/reportflow/repositories.py"
    source = path.read_text(encoding="utf-8")
    unsafe = source.replace(
        "raise TemplateNotFound()",
        'raise RecordNotFound("模板不存在")',
        1,
    )
    if unsafe == source:
        raise AssertionError("typed repository absence anchor mismatch")
    path.write_text(unsafe, encoding="utf-8")
    with pytest.raises(SystemExit, match="generic RecordNotFound"):
        validate_typed_control_flow_contract(tmp_path)


def test_typed_control_flow_contract_rejects_api_message_classification(
    tmp_path: Path,
):
    _copy_typed_control_flow_sources(tmp_path)
    path = tmp_path / "src/reportflow/production_api.py"
    source = path.read_text(encoding="utf-8")
    safe_block = """        except ImageAssetNotFound as exc:
            raise HTTPException(status_code=422, detail="图片资产不存在或已过期") from exc
        except RecordNotFound as exc:
"""
    unsafe_block = """        except RecordNotFound as exc:
            if "图片资产" in str(exc):
                raise HTTPException(status_code=422, detail="图片资产不存在或已过期") from exc
"""
    if source.count(safe_block) != 1:
        raise AssertionError("typed image absence API anchor mismatch")
    path.write_text(source.replace(safe_block, unsafe_block, 1), encoding="utf-8")
    with pytest.raises(SystemExit, match="typed image-asset absence|exception text"):
        validate_typed_control_flow_contract(tmp_path)


def test_typed_control_flow_contract_rejects_generic_render_timeout(
    tmp_path: Path,
):
    _copy_typed_control_flow_sources(tmp_path)
    path = tmp_path / "src/reportflow/generation_worker.py"
    source = path.read_text(encoding="utf-8")
    unsafe = source.replace(
        "except DocumentRenderTimeout:",
        "except ArtifactValidationError as exc:",
        1,
    )
    if unsafe == source:
        raise AssertionError("typed render timeout worker anchor mismatch")
    path.write_text(unsafe, encoding="utf-8")
    with pytest.raises(SystemExit, match="typed timeout classification"):
        validate_typed_control_flow_contract(tmp_path)

