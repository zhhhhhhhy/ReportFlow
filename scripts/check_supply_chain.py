#!/usr/bin/env python3
"""Validate ReportFlow's checked-in dependency and image supply-chain contract."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
LOCK_FILES = (
    ROOT / "requirements.lock",
    ROOT / "requirements-test.lock",
    ROOT / "requirements-build.lock",
)
EXACT_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9_.-]+)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)$"
)
HASH_OPTION = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")
IMAGE_LINE = re.compile(r"^\s*image:\s*([^\s#]+)")
ACTION_USE_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*[\"\']?([^\"\'\s#]+)")
FULL_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")
FULL_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
KUBERNETES_PLACEHOLDER_IMAGE = (
    "reportflow.invalid/reportflow@sha256:"
    "0000000000000000000000000000000000000000000000000000000000000000"
)

API_ROUTE_ROLE_POLICY = {
    ("POST", "/api/v1/templates"): "member",
    ("POST", "/api/v1/image-assets"): "member",
    ("GET", "/api/v1/templates"): "member",
    ("GET", "/api/v1/templates/{version_id}"): "member",
    ("POST", "/api/v1/templates/{version_id}/archive"): "editor",
    ("GET", "/api/v1/templates/{version_id}/suggestions"): "member",
    ("PUT", "/api/v1/templates/{version_id}/annotations"): "editor",
    ("POST", "/api/v1/generation-jobs"): "member",
    ("GET", "/api/v1/generation-jobs/{job_id}"): "member",
    ("POST", "/api/v1/generation-jobs/{job_id}/cancel"): "member",
    ("GET", "/api/v1/artifacts/{artifact_id}/download"): "member",
}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def validate_lock(path: Path) -> None:
    source = read(path)
    for marker in ("wheel-only", "hash-verified", "refresh_dependency_hashes.py"):
        if marker not in source:
            raise SystemExit(f"{path.name}: hash-lock provenance missing: {marker}")
    logical_lines: list[str] = []
    current = ""
    for number, raw_line in enumerate(source.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if (
            (line.startswith("-") and not (current and line.startswith("--hash=")))
            or "://" in line
        ):
            raise SystemExit(f"{path.name}:{number}: lock directive or URL is forbidden")
        continued = line.endswith("\\")
        fragment = line[:-1].strip() if continued else line
        current = f"{current} {fragment}".strip()
        if not continued:
            logical_lines.append(current)
            current = ""
    if current:
        raise SystemExit(f"{path.name}: unterminated requirement continuation")
    if not logical_lines:
        raise SystemExit(f"{path.name}: lock file is empty")
    seen_names: set[str] = set()
    for logical in logical_lines:
        tokens = logical.split()
        if not tokens or not EXACT_REQUIREMENT.fullmatch(tokens[0]):
            raise SystemExit(f"{path.name}: requirement is not exact-pinned")
        name = re.split(r"==", tokens[0], maxsplit=1)[0]
        normalized_name = re.sub(r"[-_.]+", "-", name).lower()
        if normalized_name in seen_names:
            raise SystemExit(f"{path.name}: duplicate requirement: {name}")
        seen_names.add(normalized_name)
        hashes = []
        for token in tokens[1:]:
            match = HASH_OPTION.fullmatch(token)
            if match is None:
                raise SystemExit(f"{path.name}: unsupported hash-lock token")
            hashes.append(match.group(1))
        if not hashes:
            raise SystemExit(f"{path.name}: requirement lacks sha256 wheel hash")
        if hashes != sorted(set(hashes)):
            raise SystemExit(f"{path.name}: hashes must be unique and sorted")


def validate_github_action_pins(workflow_root: Path) -> None:
    workflows = sorted(workflow_root.glob("*.yml")) + sorted(workflow_root.glob("*.yaml"))
    if not workflows:
        raise SystemExit(f"{workflow_root}: no GitHub Actions workflows found")
    for path in workflows:
        for number, line in enumerate(read(path).splitlines(), 1):
            match = ACTION_USE_LINE.match(line)
            if match is None:
                continue
            action = match.group(1)
            if action.startswith("./"):
                continue
            if action.startswith("docker://"):
                _image, separator, digest = action.rpartition("@")
                if not separator or not FULL_IMAGE_DIGEST.fullmatch(digest):
                    raise SystemExit(
                        f"{path}:{number}: Docker action must use a full sha256 digest: {action}"
                    )
                continue
            _repository, separator, reference = action.rpartition("@")
            if not separator or not FULL_COMMIT_SHA.fullmatch(reference):
                raise SystemExit(
                    f"{path}:{number}: GitHub Action must use a full commit SHA: {action}"
                )


def validate_dependency_install_contract(root: Path) -> None:
    dockerfile = read(root / "Dockerfile")
    for marker in (
        "--require-hashes",
        "--only-binary=:all:",
        "-r requirements.lock -r requirements-build.lock",
    ):
        if marker not in dockerfile:
            raise SystemExit(f"Dockerfile dependency hash contract missing: {marker}")
    workflow = read(root / ".github/workflows/ci.yml")
    for marker in (
        "Verify wheel-only dependency hash locks",
        "python scripts/refresh_dependency_hashes.py",
        "--require-hashes --only-binary=:all:",
        "-r requirements.lock -r requirements-test.lock -r requirements-build.lock",
    ):
        if marker not in workflow:
            raise SystemExit(f"CI dependency hash contract missing: {marker}")
    refresh_source = read(root / "scripts/refresh_dependency_hashes.py")
    for marker in (
        'PYPI_HOST = "pypi.org"',
        'item.get("packagetype") == "bdist_wheel"',
        'not item.get("yanked", False)',
        "temporary.replace(path)",
        "DEPENDENCY_HASH_LOCK_OK",
    ):
        if marker not in refresh_source:
            raise SystemExit(f"dependency hash refresh contract missing: {marker}")


def validate_api_route_authorization_contract(root: Path) -> None:
    """Require every business route to pass an explicitly reviewed RBAC gate."""
    path = root / "src/reportflow/production_api.py"
    tree = ast.parse(read(path))
    discovered: dict[tuple[str, str], ast.AsyncFunctionDef] = {}
    for function in (
        node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
    ):
        for decorator in function.decorator_list:
            if (
                not isinstance(decorator, ast.Call)
                or not isinstance(decorator.func, ast.Attribute)
                or not isinstance(decorator.func.value, ast.Name)
                or decorator.func.value.id != "app"
                or not decorator.args
                or not isinstance(decorator.args[0], ast.Constant)
                or not isinstance(decorator.args[0].value, str)
                or not decorator.args[0].value.startswith("/api/v1")
            ):
                continue
            key = (decorator.func.attr.upper(), decorator.args[0].value)
            if key in discovered:
                raise SystemExit(f"duplicate API route authorization policy target: {key}")
            discovered[key] = function

    missing_policy = set(discovered) - set(API_ROUTE_ROLE_POLICY)
    missing_route = set(API_ROUTE_ROLE_POLICY) - set(discovered)
    if missing_policy:
        raise SystemExit(
            f"API route lacks reviewed authorization policy: {sorted(missing_policy)}"
        )
    if missing_route:
        raise SystemExit(
            f"reviewed API authorization route is missing: {sorted(missing_route)}"
        )

    for key, expected_role in API_ROUTE_ROLE_POLICY.items():
        function = discovered[key]
        principal_calls = []
        role_calls = []
        for node in ast.walk(function):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "principal":
                principal_calls.append(node)
            elif node.func.id == "require_role_or_403":
                role_calls.append(node)
        if len(principal_calls) != 1:
            raise SystemExit(f"API route must authenticate exactly once: {key}")
        if len(role_calls) != 1:
            raise SystemExit(f"API route must authorize exactly once: {key}")
        role_call = role_calls[0]
        if (
            len(role_call.args) != 3
            or not isinstance(role_call.args[0], ast.Name)
            or role_call.args[0].id != "request"
            or not isinstance(role_call.args[1], ast.Name)
            or role_call.args[1].id != "user"
            or not isinstance(role_call.args[2], ast.Constant)
            or role_call.args[2].value != expected_role
        ):
            raise SystemExit(
                f"API route authorization role mismatch: {key} requires {expected_role}"
            )
        if principal_calls[0].lineno >= role_call.lineno:
            raise SystemExit(f"API route authorizes before authentication: {key}")
        first_statements = function.body[:2]
        if len(first_statements) != 2 or role_call.lineno != first_statements[1].lineno:
            raise SystemExit(
                f"API route must authorize before business processing: {key}"
            )


def validate_local_api_fail_closed_contract(root: Path) -> None:
    path = root / "src/reportflow/api.py"
    source = read(path)
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    guard = functions.get("_require_local_api_environment")
    factory = functions.get("create_app")
    if guard is None or factory is None:
        raise SystemExit("local compatibility API environment guard is missing")
    guard_source = ast.get_source_segment(source, guard) or ""
    for marker in (
        'os.getenv("REPORTFLOW_ENVIRONMENT", "development")',
        'environment != "development"',
        "reportflow.api_server",
    ):
        if marker not in guard_source:
            raise SystemExit(f"local compatibility API guard is incomplete: {marker}")
    first_statement = factory.body[0] if factory.body else None
    if not (
        isinstance(first_statement, ast.Expr)
        and isinstance(first_statement.value, ast.Call)
        and isinstance(first_statement.value.func, ast.Name)
        and first_statement.value.func.id == "_require_local_api_environment"
    ):
        raise SystemExit(
            "local compatibility API must reject non-development before initialization"
        )


def validate_identity_lifecycle_contract(root: Path) -> None:
    path = root / "scripts/provision_identity.py"
    source = read(path)
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    expected = {
        "provision_identity": "identity.membership.provisioned",
        "revoke_identity": "identity.membership.revoked",
    }
    for function_name, action in expected.items():
        function = functions.get(function_name)
        if function is None:
            raise SystemExit(f"identity lifecycle operation missing: {function_name}")
        parameters = {
            argument.arg
            for argument in (*function.args.args, *function.args.kwonlyargs)
        }
        if "request_id" not in parameters:
            raise SystemExit(f"identity lifecycle audit request_id missing: {function_name}")
        function_source = ast.get_source_segment(source, function) or ""
        calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
        audit_calls = [
            call
            for call in calls
            if isinstance(call.func, ast.Name) and call.func.id == "AuditEvent"
        ]
        commit_calls = [
            call
            for call in calls
            if isinstance(call.func, ast.Attribute) and call.func.attr == "commit"
        ]
        if not audit_calls or not commit_calls or action not in function_source:
            raise SystemExit(f"identity lifecycle atomic audit missing: {function_name}")
        if max(call.lineno for call in audit_calls) >= min(
            call.lineno for call in commit_calls
        ):
            raise SystemExit(f"identity lifecycle commits before audit: {function_name}")
    revoke = functions["revoke_identity"]
    if not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "delete"
        for node in ast.walk(revoke)
    ):
        raise SystemExit("identity revoke does not delete membership")
    for marker in (
        "verify_identity_provisioner_database_privileges",
        "pg_advisory_xact_lock",
        "validate_request_id",
        "MissingEnvironment",
        "IDENTITY_CHANGE_FAILED",
    ):
        if marker not in source:
            raise SystemExit(f"identity lifecycle boundary missing: {marker}")


def validate_job_error_disclosure_contract(root: Path) -> None:
    jobs_source = read(root / "src/reportflow/jobs.py")
    for marker in (
        "PUBLIC_JOB_ERROR_MESSAGES",
        "GENERATION_CANCELED",
        "GENERATION_INPUT_INVALID",
        "GENERATION_OUTPUT_INVALID",
        "GENERATION_FAILED",
        "def public_job_error(",
    ):
        if marker not in jobs_source:
            raise SystemExit(f"public job error catalog missing: {marker}")

    api_path = root / "src/reportflow/production_api.py"
    api_source = read(api_path)
    api_tree = ast.parse(api_source)
    payload_function = next(
        (
            node
            for node in api_tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_job_payload"
        ),
        None,
    )
    if payload_function is None:
        raise SystemExit("public job payload boundary is missing")
    payload_source = ast.get_source_segment(api_source, payload_function) or ""
    if "public_job_error(" not in payload_source:
        raise SystemExit("public job payload does not use the error catalog")
    for forbidden in (
        '\"error_code\": job.error_code',
        '\"error_message\": job.error_message',
    ):
        if forbidden in payload_source:
            raise SystemExit(
                "public job payload exposes persisted internal error details"
            )

    worker_source = read(root / "src/reportflow/generation_worker.py")
    worker_tree = ast.parse(worker_source)
    dispatcher = next(
        (
            node
            for node in worker_tree.body
            if isinstance(node, ast.ClassDef) and node.name == "OutboxDispatcher"
        ),
        None,
    )
    dispatcher_source = (
        ast.get_source_segment(worker_source, dispatcher) if dispatcher else ""
    )
    if not dispatcher_source or "type(exc).__name__" not in dispatcher_source:
        raise SystemExit("outbox failure persistence lacks bounded exception type")
    if "str(exc)" in dispatcher_source:
        raise SystemExit("outbox failure persistence exposes exception text")


def validate_form_error_disclosure_contract(root: Path) -> None:
    errors_source = read(root / "src/reportflow/errors.py")
    for marker in (
        "PUBLIC_FORM_VALIDATION_MESSAGE",
        "PUBLIC_FORM_ISSUE_MESSAGES",
        "MAX_PUBLIC_FORM_ISSUES",
        "def public_form_validation_issues(",
        'field_key = (',
        'else "*"',
    ):
        if marker not in errors_source:
            raise SystemExit(f"public form error boundary missing: {marker}")

    validation_source = read(root / "src/reportflow/validation.py")
    for marker in (
        "unknown_fields_present = False",
        "oversized_field_key_present = False",
        '"field_key": "*"',
        '"code": "unknown_field"',
    ):
        if marker not in validation_source:
            raise SystemExit(f"form validation reflection boundary missing: {marker}")

    api_path = root / "src/reportflow/production_api.py"
    api_source = read(api_path)
    api_tree = ast.parse(api_source)
    route = next(
        (
            node
            for node in ast.walk(api_tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "create_generation_job"
        ),
        None,
    )
    if route is None:
        raise SystemExit("generation form error response route is missing")
    route_source = ast.get_source_segment(api_source, route) or ""
    for marker in (
        "PUBLIC_FORM_VALIDATION_MESSAGE",
        "public_form_validation_issues(",
        "allowed_field_keys",
    ):
        if marker not in route_source:
            raise SystemExit(f"generation form error response is not sanitized: {marker}")
    for forbidden in (
        '"issues": exc.issues',
        '"message": str(exc)',
    ):
        if forbidden in route_source:
            raise SystemExit("generation form error response exposes internal details")


def validate_http_error_disclosure_contract(root: Path) -> None:
    path = root / "src/reportflow/production_api.py"
    source = read(path)
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    http_handler = functions.get("handled_http_exception")
    validation_handler = functions.get("handled_request_validation_error")
    if http_handler is None or validation_handler is None:
        raise SystemExit("production API public exception handlers are missing")

    http_source = ast.get_source_segment(source, http_handler) or ""
    for marker in (
        '"BAD_REQUEST"',
        '"AUTHENTICATION_REQUIRED"',
        '"FORBIDDEN"',
        '"NOT_FOUND"',
        '"CONFLICT"',
        '"VALIDATION_FAILED"',
        '"DEPENDENCY_UNAVAILABLE"',
        '"INTERNAL_ERROR"',
    ):
        if marker not in http_source:
            raise SystemExit(f"public HTTP error catalog missing: {marker}")
    for forbidden in ("exc.detail", "str(exc)", "repr(exc)"):
        if forbidden in http_source:
            raise SystemExit("HTTP exception handler exposes internal detail")

    validation_source = ast.get_source_segment(source, validation_handler) or ""
    for forbidden in (
        'error.get("input")',
        'error.get("ctx")',
        "exc.body",
        "str(exc)",
        "repr(exc)",
    ):
        if forbidden in validation_source:
            raise SystemExit("request validation response reflects raw input")

    def references_exception_unsafely(node: ast.AST) -> bool:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "public_form_validation_issues"
        ):
            return False
        if isinstance(node, ast.Name) and node.id == "exc":
            return True
        return any(
            references_exception_unsafely(child)
            for child in ast.iter_child_nodes(node)
        )

    for call in (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            isinstance(node.func, ast.Name)
            and node.func.id == "JSONResponse"
        )
    ):
        content = next(
            (
                keyword.value
                for keyword in call.keywords
                if keyword.arg == "content"
            ),
            None,
        )
        if content is not None and references_exception_unsafely(content):
            raise SystemExit("JSON response directly exposes exception data")


def validate_typed_control_flow_contract(root: Path) -> None:
    repository_path = root / "src/reportflow/repositories.py"
    repository_source = read(repository_path)
    repository_tree = ast.parse(repository_source)
    required_not_found_types = {
        "TemplateNotFound",
        "TemplateVersionNotFound",
        "ImageAssetNotFound",
        "TenantNotFound",
        "GenerationJobNotFound",
        "ArtifactNotFound",
    }
    declared_types = {
        node.name
        for node in repository_tree.body
        if isinstance(node, ast.ClassDef)
    }
    missing_types = required_not_found_types - declared_types
    if missing_types:
        raise SystemExit(
            f"typed record-not-found taxonomy missing: {sorted(missing_types)}"
        )
    for node in ast.walk(repository_tree):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        if isinstance(target, ast.Name) and target.id == "RecordNotFound":
            raise SystemExit(
                "repository business control flow uses generic RecordNotFound"
            )

    api_source = read(root / "src/reportflow/production_api.py")
    api_tree = ast.parse(api_source)
    generation_route = next(
        (
            node
            for node in ast.walk(api_tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "create_generation_job"
        ),
        None,
    )
    route_source = (
        ast.get_source_segment(api_source, generation_route)
        if generation_route is not None
        else ""
    )
    if "except ImageAssetNotFound as exc:" not in route_source:
        raise SystemExit("generation API does not use typed image-asset absence")
    if '"图片资产" in str(exc)' in route_source:
        raise SystemExit("generation API classifies absence by exception text")

    errors_source = read(root / "src/reportflow/errors.py")
    renderer_source = read(root / "src/reportflow/isolated_renderer.py")
    worker_source = read(root / "src/reportflow/generation_worker.py")
    if "class DocumentRenderTimeout(ArtifactValidationError):" not in errors_source:
        raise SystemExit("typed document-render timeout is missing")
    if 'raise DocumentRenderTimeout("文档生成超时")' not in renderer_source:
        raise SystemExit("isolated renderer does not raise typed timeout")
    for marker in (
        "except DocumentRenderTimeout:",
        'DOCUMENT_RENDER_OUTCOMES.labels("timeout").inc()',
    ):
        if marker not in worker_source:
            raise SystemExit(f"worker typed timeout classification missing: {marker}")
    if 'str(exc) == "文档生成超时"' in worker_source:
        raise SystemExit("worker classifies timeout by exception text")


def validate_ci_release_contract(path: Path) -> None:
    source = read(path)
    required = (
        "persist-credentials: false",
        "Verify wheel-only dependency hash locks",
        "--require-hashes --only-binary=:all:",
        "python scripts/refresh_dependency_hashes.py",
        "WHEEL_BEHAVIOR_CONTRACT_OK",
        '"reportflow/api.py": (',
        '"_require_local_api_environment"',
        '"spool_multipart_body"',
        '"REPORTFLOW_API_TEMP_SPOOL_BUDGET_BYTES"',
        '"REPORTFLOW_READINESS_TIMEOUT_SECONDS"',
        '"REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS"',
        '"reportflow/readiness.py": (',
        '"REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED"',
        '"REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE"',
        '"REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED"',
        '"REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID"',
        '"REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT"',
        '"reportflow/idempotency.py": (',
        '"reportflow/metrics.py": (',
        '"IDEMPOTENCY_MIGRATION_WINDOW_EXPIRED"',
        '"count_raw_idempotency_keys"',
        '"DatabaseMigrationSettings"',
        '"REPORTFLOW_DATABASE_RUNTIME_ROLE"',
        '"RUNTIME_TABLE_PRIVILEGE_POLICY"',
        '"IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY"',
        '"apply_database_role_grants"',
        '"verify_identity_provisioner_database_privileges"',
        '"verify_runtime_database_privileges"',
        '"reportflow/artifact_cleanup.py"',
        '"async def claim_expired_artifacts("',
        '"async def renew_artifact_cleanup_claim("',
        '"_template_version_lock_statement"',
        '".with_for_update(of=TemplateVersion)"',
        '"Keep append-only audit tables write-only"',
        "ALEMBIC_HEAD_MATCHES_APPLICATION",
        "downgrade --sql 0011_idempotency_digest:base",
        'grep -q "ADD COLUMN canceled_at"',
        'grep -q "DROP COLUMN canceled_at"',
        'grep -q "ADD COLUMN cleanup_claimed_at"',
        'grep -q "ADD COLUMN cleanup_claim_token"',
        'grep -q "DROP COLUMN cleanup_claimed_at"',
        'grep -q "DROP COLUMN cleanup_claim_token"',
        'grep -q "ADD COLUMN idempotency_key_digest"',
        'grep -q "DROP COLUMN idempotency_key_digest"',
        'grep -q "ux_generation_tenant_idempotency_digest"',
        'grep -q "ix_artifacts_cleanup_claim"',
        'grep -q "ix_image_assets_cleanup_claim"',
        'EXPECTED_SCHEMA_REVISION = "0011_idempotency_digest"',
        "aquasecurity/trivy-action@",
        "image-ref: reportflow:dev",
        "severity: HIGH,CRITICAL",
        "ignore-unfixed: true",
        "exit-code: 1",
        "docker compose build api",
        "format: cyclonedx",
        "output: reportflow-sbom.cdx.json",
        "skip-setup-trivy: true",
        "CYCLONEDX_SBOM_OK",
        "actions/upload-artifact@",
        "retention-days: 30",
        "docker compose up -d",
    )
    for marker in required:
        if marker not in source:
            raise SystemExit(f"{path}: CI release contract missing: {marker}")
    if "downgrade --sql 0010_cleanup_claims:base" in source:
        raise SystemExit(f"{path}: CI rollback stops before the application schema head")
    build_at = source.index("docker compose build api")
    scan_at = source.index("aquasecurity/trivy-action@")
    sbom_at = source.index("format: cyclonedx")
    upload_at = source.index("actions/upload-artifact@")
    start_at = source.index("docker compose up -d")
    if not build_at < scan_at < sbom_at < upload_at < start_at:
        raise SystemExit(
            f"{path}: image must be built, scanned, documented, retained, then started"
        )


def validate_shared_application_image(path: Path) -> None:
    source = read(path)
    if source.count("    image: reportflow:dev") != 2:
        raise SystemExit(f"{path}: API and Worker must use the same explicit image")
    if source.count("    build: .") != 1:
        raise SystemExit(f"{path}: the shared application image must be built exactly once")
    worker_start = source.find("  worker:\n")
    if worker_start < 0:
        raise SystemExit(f"{path}: missing Compose worker service")
    if "    build:" in source[worker_start:]:
        raise SystemExit(f"{path}: Worker must consume the API-built image without rebuilding")


def validate_images(
    path: Path,
    *,
    require_reportflow: bool = False,
    require_digest: bool = False,
) -> None:
    images = [match.group(1) for line in read(path).splitlines() if (match := IMAGE_LINE.match(line))]
    if require_reportflow and KUBERNETES_PLACEHOLDER_IMAGE not in images:
        raise SystemExit(f"{path}: no explicit reportflow image reference")
    for image in images:
        if image.endswith(":latest"):
            raise SystemExit(f"{path}: floating latest image is forbidden: {image}")
        if "@sha256:" in image:
            continue
        if require_digest:
            raise SystemExit(f"{path}: Kubernetes image must use a full digest: {image}")
        if ":" not in image.rsplit("/", 1)[-1]:
            raise SystemExit(f"{path}: image must carry a tag or digest: {image}")


def validate_kubernetes_release_images(root: Path) -> None:
    workload_paths = (
        root / "deploy/kubernetes/base/api-deployment.yaml",
        root / "deploy/kubernetes/base/worker-deployment.yaml",
        root / "deploy/kubernetes/base/migration-job.yaml",
        root / "deploy/kubernetes/base/preflight-job.yaml",
    )
    for path in workload_paths:
        images = [
            match.group(1)
            for line in read(path).splitlines()
            if (match := IMAGE_LINE.match(line))
        ]
        if images != [KUBERNETES_PLACEHOLDER_IMAGE]:
            raise SystemExit(
                f"{path}: base workload must carry exactly one fail-closed placeholder image"
            )


def validate_database_secret_isolation(root: Path) -> None:
    workloads = {
        "api-deployment.yaml": ("api", "reportflow-runtime"),
        "worker-deployment.yaml": ("worker", "reportflow-runtime"),
        "migration-job.yaml": ("migrate", "reportflow-migration"),
        "preflight-job.yaml": ("preflight", "reportflow-runtime"),
    }
    base = root / "deploy/kubernetes/base"
    for filename, (container_name, expected_secret) in workloads.items():
        path = base / filename
        try:
            document = yaml.safe_load(read(path))
            containers = document["spec"]["template"]["spec"]["containers"]
        except (KeyError, TypeError, yaml.YAMLError) as exc:
            raise SystemExit(f"{path}: invalid workload secret structure") from exc
        matches = [
            container
            for container in containers
            if isinstance(container, dict) and container.get("name") == container_name
        ]
        if len(matches) != 1:
            raise SystemExit(f"{path}: database credential container identity is invalid")
        container = matches[0]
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
            raise SystemExit(
                f"{path}: must reference only database credential boundary {expected_secret}"
            )
        if filename == "migration-job.yaml" and container.get("command") != [
            "python",
            "scripts/migrate_database.py",
        ]:
            raise SystemExit(f"{path}: migration must reconcile role grants")


def validate_compose_runtime_security(path: Path) -> None:
    text = read(path)
    for service in ("api", "worker"):
        start = text.find(f"  {service}:\n")
        if start < 0:
            raise SystemExit(f"{path}: missing Compose service {service}")
        next_service = re.search(r"\n  [A-Za-z][A-Za-z0-9_-]*:\n", text[start + 4:])
        end = -1 if next_service is None else start + 4 + next_service.start()
        section = text[start:] if end < 0 else text[start:end]
        required_settings = [
            "    read_only: true",
            "      - no-new-privileges:true",
            "    cap_drop:",
        ]
        if service == "api":
            required_settings.append("/tmp:size=1g")
        if service == "worker":
            required_settings.append("reportflow-worker-ready")
        for required in required_settings:
            if required not in section:
                raise SystemExit(f"{path}: {service} missing runtime security setting {required.strip()}")


def validate_kubernetes_runtime_security(path: Path) -> None:
    text = read(path)
    if "containers:" not in text:
        return
    for required in (
        "runAsNonRoot: true",
        "readOnlyRootFilesystem: true",
        "allowPrivilegeEscalation: false",
        'drop: ["ALL"]',
    ):
        if required not in text:
            raise SystemExit(f"{path}: missing Kubernetes runtime security setting {required}")


def validate_atomic_audit_contract(root: Path) -> None:
    """Require critical business mutations to stage audit rows before commit."""
    repository_path = root / "src/reportflow/repositories.py"
    tree = ast.parse(read(repository_path))
    required_methods = {
        "TemplateRepository": {
            "create_version",
            "archive_version",
            "save_version_annotations",
        },
        "ImageAssetRepository": {"create", "mark_deleted"},
        "GenerationJobRepository": {
            "create_or_get",
            "cancel",
            "mark_failed",
            "mark_artifact_deleted",
            "mark_succeeded",
        },
    }
    classes = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    }
    for class_name, method_names in required_methods.items():
        class_node = classes.get(class_name)
        if class_node is None:
            raise SystemExit(f"atomic audit repository class missing: {class_name}")
        methods = {
            node.name: node
            for node in class_node.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for method_name in method_names:
            method = methods.get(method_name)
            if method is None:
                raise SystemExit(
                    f"atomic audit repository method missing: {class_name}.{method_name}"
                )
            parameters = {
                argument.arg
                for argument in (*method.args.args, *method.args.kwonlyargs)
            }
            stages_audit = any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_stage_audit"
                for node in ast.walk(method)
            )
            if "audit" not in parameters or not stages_audit:
                raise SystemExit(
                    f"critical mutation lacks transaction-staged audit: "
                    f"{class_name}.{method_name}"
                )

    critical_actions = {
        "template.upload",
        "template.archived",
        "template.annotations.updated",
        "image_asset.uploaded",
        "generation.requested",
        "generation.canceled",
        "generation.succeeded",
        "generation.failed",
        "artifact.expired",
        "image_asset.expired",
    }
    for relative in (
        "src/reportflow/production_api.py",
        "src/reportflow/production_service.py",
        "src/reportflow/generation_worker.py",
        "src/reportflow/artifact_cleanup.py",
    ):
        source = read(root / relative)
        source_tree = ast.parse(source)
        for call in (
            node for node in ast.walk(source_tree) if isinstance(node, ast.Call)
        ):
            function_name = (
                call.func.id
                if isinstance(call.func, ast.Name)
                else call.func.attr
                if isinstance(call.func, ast.Attribute)
                else ""
            )
            if function_name not in {"audit_best_effort", "_audit_best_effort", "append"}:
                continue
            action = next(
                (
                    keyword.value.value
                    for keyword in call.keywords
                    if keyword.arg == "action"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ),
                None,
            )
            if action in critical_actions:
                raise SystemExit(
                    f"{relative}: critical action uses post-commit best-effort audit: {action}"
                )


def validate_kubernetes_network_contract(root: Path) -> None:
    policy_path = root / "deploy/kubernetes/base/network-policy.yaml"
    if not policy_path.is_file():
        raise SystemExit(f"{policy_path}: NetworkPolicy baseline is missing")
    policy = read(policy_path)
    for required in (
        "name: reportflow-api-network",
        "name: reportflow-worker-network",
        "name: reportflow-migration-network",
        "name: reportflow-preflight-network",
        "policyTypes:",
        "port: 53",
        "port: 443",
        "port: 5432",
        "port: 6379",
    ):
        if required not in policy:
            raise SystemExit(f"{policy_path}: missing network policy contract {required}")
    worker_path = root / "deploy/kubernetes/base/worker-deployment.yaml"
    worker = read(worker_path)
    for required in (
        "readinessProbe:",
        "reportflow-worker-ready",
        "reportflow-worker-heartbeat",
    ):
        if required not in worker:
            raise SystemExit(f"{worker_path}: missing Worker probe contract {required}")
    preflight_path = root / "deploy/kubernetes/base/preflight-job.yaml"
    preflight = read(preflight_path)
    for required in (
        "scripts/production_preflight.py",
        "--require-production",
        "--json",
        "configMapRef:",
        "secretRef:",
        "memory: 1Gi",
    ):
        if required not in preflight:
            raise SystemExit(f"{preflight_path}: missing preflight contract {required}")


def main() -> None:
    for path in LOCK_FILES:
        validate_lock(path)
    validate_dependency_install_contract(ROOT)
    validate_api_route_authorization_contract(ROOT)
    validate_local_api_fail_closed_contract(ROOT)
    validate_identity_lifecycle_contract(ROOT)
    validate_job_error_disclosure_contract(ROOT)
    validate_form_error_disclosure_contract(ROOT)
    validate_http_error_disclosure_contract(ROOT)
    validate_typed_control_flow_contract(ROOT)
    validate_github_action_pins(ROOT / ".github/workflows")
    validate_ci_release_contract(ROOT / ".github/workflows/ci.yml")
    validate_atomic_audit_contract(ROOT)

    project = read(ROOT / "pyproject.toml")
    if '"cryptography>=50.0.0,<51.0"' not in project:
        raise SystemExit("direct backup-signature dependency is missing")
    if '"PyYAML>=6.0.0,<7.0"' not in project:
        raise SystemExit("direct release-manifest YAML dependency is missing")

    s3_policy_path = ROOT / "deploy/s3/bucket-policy-aes256.example.json"
    try:
        s3_policy = json.loads(read(s3_policy_path))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit("S3 bucket policy baseline is invalid") from exc
    policy_text = json.dumps(s3_policy, sort_keys=True)
    for required in (
        "DenyInsecureTransport",
        "DenyMissingEncryptionHeader",
        "DenyWrongEncryptionHeader",
        "s3:x-amz-server-side-encryption",
        "AES256",
    ):
        if required not in policy_text:
            raise SystemExit(f"S3 bucket policy contract missing: {required}")

    dockerfile = read(ROOT / "Dockerfile")
    from_lines = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.strip().upper().startswith("FROM ")
    ]
    if len(from_lines) != 1:
        raise SystemExit("Dockerfile must have exactly one base image")
    from_match = re.fullmatch(r"FROM\s+(\S+)", from_lines[0], flags=re.IGNORECASE)
    if from_match is None:
        raise SystemExit("Dockerfile base image syntax is not auditable")
    base_image = from_match.group(1)
    _base_name, separator, base_digest = base_image.rpartition("@")
    if not separator or not FULL_IMAGE_DIGEST.fullmatch(base_digest):
        raise SystemExit("Dockerfile base image must use a full sha256 digest")
    if "USER reportflow" not in dockerfile:
        raise SystemExit("Dockerfile must switch to the reportflow non-root user")
    if "ca-certificates" not in dockerfile:
        raise SystemExit("Dockerfile must install the CA trust bundle")
    for required in ("libreoffice-writer", "fonts-noto-cjk"):
        if required not in dockerfile:
            raise SystemExit(f"Dockerfile PDF runtime dependency missing: {required}")
    if "COPY scripts ./scripts" not in dockerfile:
        raise SystemExit("Dockerfile must include operational scripts")
    if "reportflow.api_server" not in dockerfile:
        raise SystemExit("Dockerfile must use the structured-logging API entrypoint")
    if not (ROOT / "src/reportflow/web/index.html").is_file():
        raise SystemExit("production UI entrypoint is missing")
    for entrypoint in ("api_server.py", "worker_server.py", "logging_config.py"):
        if not (ROOT / "src/reportflow" / entrypoint).is_file():
            raise SystemExit(f"production entrypoint is missing: {entrypoint}")

    compose_path = ROOT / "docker-compose.yml"
    validate_images(compose_path)
    validate_compose_runtime_security(compose_path)
    validate_shared_application_image(compose_path)
    compose = read(compose_path)
    for module in ("reportflow.api_server", "reportflow.worker_server"):
        if module not in compose:
            raise SystemExit(f"Compose does not use production entrypoint {module}")
    if "/tmp:size=1g" not in compose:
        raise SystemExit("Compose API download spool must have a 1 GiB tmpfs budget")
    for required in (
        "urlopen('http://127.0.0.1:8000/health/ready', timeout=3)",
        "timeout: 5s",
    ):
        if required not in compose:
            raise SystemExit(f"Compose bounded readiness probe missing: {required}")
    for required in (
        'REPORTFLOW_PDF_CONVERSION_ENABLED: "true"',
        "REPORTFLOW_PDF_CONVERTER_PATH: /usr/bin/soffice",
    ):
        if compose.count(required) != 2:
            raise SystemExit(f"Compose PDF conversion contract missing: {required}")
    for path in sorted((ROOT / "deploy").rglob("*.yaml")):
        validate_images(
            path,
            require_reportflow=path.name.endswith("-deployment.yaml"),
            require_digest=True,
        )
        validate_kubernetes_runtime_security(path)
    validate_kubernetes_release_images(ROOT)
    validate_database_secret_isolation(ROOT)
    for path, module in (
        (ROOT / "deploy/kubernetes/base/api-deployment.yaml", "reportflow.api_server"),
        (ROOT / "deploy/kubernetes/base/worker-deployment.yaml", "reportflow.worker_server"),
    ):
        if module not in read(path):
            raise SystemExit(f"{path}: production entrypoint missing: {module}")
    api_deployment = read(ROOT / "deploy/kubernetes/base/api-deployment.yaml")
    for required in (
        "terminationGracePeriodSeconds: 30",
        "ephemeral-storage: 1Gi",
        "sizeLimit: 1Gi",
        "httpHeaders:",
        "value: reportflow-api",
        "timeoutSeconds: 5",
    ):
        if required not in api_deployment:
            raise SystemExit(f"API HTTP/spool contract missing: {required}")
    if api_deployment.count("value: reportflow-api") != 3:
        raise SystemExit("all API probes must use the explicit trusted Host")
    worker_deployment = read(ROOT / "deploy/kubernetes/base/worker-deployment.yaml")
    if "terminationGracePeriodSeconds: 180" not in worker_deployment:
        raise SystemExit("Worker termination grace period does not cover bounded job drain")
    configmap = read(ROOT / "deploy/kubernetes/base/configmap.yaml")
    for required in (
        "REPORTFLOW_ARTIFACT_DOWNLOAD_TEMP_DIR",
        "REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS",
        "REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES",
        'REPORTFLOW_API_TEMP_SPOOL_BUDGET_BYTES: "1073741824"',
        "REPORTFLOW_MAX_MULTIPART_OVERHEAD_BYTES",
        "REPORTFLOW_MAX_MULTIPART_FORM_FIELD_BYTES",
        "REPORTFLOW_REQUEST_BODY_TIMEOUT_SECONDS",
        "REPORTFLOW_MAX_CONCURRENT_TEMPLATE_UPLOADS",
        "REPORTFLOW_UPLOAD_ACQUIRE_TIMEOUT_SECONDS",
        "REPORTFLOW_UPLOAD_RETRY_AFTER_SECONDS",
        "REPORTFLOW_UPLOAD_SPOOL_MEMORY_THRESHOLD_BYTES",
        "REPORTFLOW_UPLOAD_SPOOL_BUDGET_BYTES",
    ):
        if required not in configmap:
            raise SystemExit(f"download spool configuration missing: {required}")
    for required in (
        'REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED: "false"',
        'REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED: "false"',
    ):
        if required not in configmap:
            raise SystemExit(f"image cleanup approval gate missing: {required}")
    if "REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS" not in configmap:
        raise SystemExit("distributed source rate-limit configuration is missing")
    for required in (
        "REPORTFLOW_API_ALLOWED_HOSTS: reportflow-api",
        'REPORTFLOW_API_LIMIT_CONCURRENCY: "200"',
        'REPORTFLOW_API_BACKLOG: "2048"',
        'REPORTFLOW_API_TIMEOUT_KEEP_ALIVE_SECONDS: "5"',
        'REPORTFLOW_API_GRACEFUL_SHUTDOWN_SECONDS: "25"',
        'REPORTFLOW_READINESS_TIMEOUT_SECONDS: "2.5"',
        'REPORTFLOW_API_H11_MAX_INCOMPLETE_EVENT_BYTES: "32768"',
    ):
        if required not in configmap:
            raise SystemExit(f"bounded API server configuration missing: {required}")
    for required in (
        "REPORTFLOW_DATABASE_STATEMENT_TIMEOUT_MS",
        "REPORTFLOW_DATABASE_LOCK_TIMEOUT_MS",
        "REPORTFLOW_DATABASE_IDLE_TRANSACTION_TIMEOUT_MS",
        "REPORTFLOW_DATABASE_MIGRATION_STATEMENT_TIMEOUT_MS",
        "REPORTFLOW_DATABASE_MIGRATION_LOCK_TIMEOUT_MS",
    ):
        if required not in configmap:
            raise SystemExit(f"PostgreSQL timeout configuration missing: {required}")
    for required in (
        'REPORTFLOW_JOB_STALE_SECONDS: "300"',
        'REPORTFLOW_JOB_LEASE_HEARTBEAT_SECONDS: "30"',
    ):
        if required not in configmap:
            raise SystemExit(f"generation job lease configuration missing: {required}")
    for required in (
        'REPORTFLOW_MAX_GENERATION_IMAGE_BYTES_PER_JOB: "104857600"',
        'REPORTFLOW_DOCUMENT_RENDER_MEMORY_BYTES: "1073741824"',
        'REPORTFLOW_DOCUMENT_RENDER_TIMEOUT_SECONDS: "120"',
        'REPORTFLOW_PDF_CONVERSION_ENABLED: "true"',
        "REPORTFLOW_PDF_CONVERTER_PATH: /usr/bin/soffice",
    ):
        if required not in configmap:
            raise SystemExit(f"isolated document-render configuration missing: {required}")
    for required in (
        "REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION: AES256",
        'REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS: "1"',
        'REPORTFLOW_S3_BUCKET_KEY_ENABLED: "false"',
        'REPORTFLOW_S3_REQUIRE_VERSIONING: "true"',
    ):
        if required not in configmap:
            raise SystemExit(
                f"S3 server-side encryption configuration missing: {required}"
            )
    for required in (
        'REPORTFLOW_OIDC_JWKS_CACHE_SECONDS: "300"',
        'REPORTFLOW_OIDC_JWKS_MIN_REFRESH_INTERVAL_SECONDS: "30"',
        'REPORTFLOW_OIDC_JWKS_LOCK_TIMEOUT_SECONDS: "2"',
        'REPORTFLOW_OIDC_LEEWAY_SECONDS: "30"',
    ):
        if required not in configmap:
            raise SystemExit(f"OIDC JWKS bounded configuration missing: {required}")
    for required in (
        'DEEPSEEK_TIMEOUT: "20"',
        'DEEPSEEK_MAX_CONCURRENT_REQUESTS: "4"',
        'DEEPSEEK_ACQUIRE_TIMEOUT_SECONDS: "0.5"',
        'DEEPSEEK_CIRCUIT_FAILURE_THRESHOLD: "3"',
        'DEEPSEEK_CIRCUIT_OPEN_SECONDS: "60"',
    ):
        if required not in configmap:
            raise SystemExit(f"DeepSeek resilience configuration missing: {required}")
    migration_source = read(ROOT / "migrations/env.py")
    for required in (
        "postgresql_connect_args",
        "database_migration_statement_timeout_ms",
        "database_migration_lock_timeout_ms",
    ):
        if required not in migration_source:
            raise SystemExit(f"Alembic timeout contract missing: {required}")
    lease_migration = read(ROOT / "migrations/versions/0008_job_leases.py")
    for required in (
        "lease_token",
        "lease_expires_at",
        "ix_generation_jobs_lease_expiry",
        "ix_generation_jobs_status_created",
    ):
        if required not in lease_migration:
            raise SystemExit(f"generation job lease migration missing: {required}")
    cancellation_migration = read(
        ROOT / "migrations/versions/0009_job_cancellation.py"
    )
    for required in (
        'revision = "0009_job_cancellation"',
        'down_revision = "0008_job_leases"',
        "canceled_at",
        "ck_generation_job_cancel_timestamp",
        "status IN ('pending', 'publishing', 'published', 'canceled')",
    ):
        if required not in cancellation_migration:
            raise SystemExit(
                f"generation cancellation migration missing: {required}"
            )
    cleanup_claim_migration = read(
        ROOT / "migrations/versions/0010_cleanup_claims.py"
    )
    for required in (
        'revision = "0010_cleanup_claims"',
        'down_revision = "0009_job_cancellation"',
        "cleanup_claimed_at",
        "cleanup_claim_token",
        "ix_artifacts_cleanup_claim",
        "ix_image_assets_cleanup_claim",
    ):
        if required not in cleanup_claim_migration:
            raise SystemExit(
                f"retention cleanup claim migration missing: {required}"
            )
    idempotency_migration = read(
        ROOT / "migrations/versions/0011_idempotency_digest.py"
    )
    for required in (
        'revision = "0011_idempotency_digest"',
        'down_revision = "0010_cleanup_claims"',
        "idempotency_key_digest",
        "ck_generation_job_idempotency_digest",
        "ux_generation_tenant_idempotency_digest",
        "postgresql_concurrently=True",
    ):
        if required not in idempotency_migration:
            raise SystemExit(
                f"idempotency digest migration missing: {required}"
            )
    worker_source = read(ROOT / "src/reportflow/generation_worker.py")
    for required in (
        "heartbeat_running",
        "JobLeaseLost",
        'f"{lease_token}/artifact.{extension}"',
        "render_document_isolated",
        "probe_pdf_converter",
        "pdf_conversion_enabled",
        "_classify_lease_loss",
        "lease_canceled",
        "JobStatus.canceled.value",
        "runtime.settings.readiness_timeout_seconds",
        "asyncio.wait_for",
    ):
        if required not in worker_source:
            raise SystemExit(f"generation job lease fencing missing: {required}")
    renderer_source = read(ROOT / "src/reportflow/isolated_renderer.py")
    for required in (
        'mp.get_context("spawn")',
        "apply_process_resource_limits",
        "_terminate_process",
        ".terminate()",
        ".kill()",
        "max_artifact_bytes",
        "pdf_converter_path",
    ):
        if required not in renderer_source:
            raise SystemExit(f"isolated document-render contract missing: {required}")
    process_limits_source = read(ROOT / "src/reportflow/process_limits.py")
    for required in ("RLIMIT_CPU", "RLIMIT_AS", "resource.setrlimit"):
        if required not in process_limits_source:
            raise SystemExit(f"child-process resource-limit contract missing: {required}")
    pdf_source = read(ROOT / "src/reportflow/renderer.py")
    for required in (
        "probe_pdf_converter",
        "subprocess.run",
        "writer_pdf_Export",
        "UserInstallation=",
        "TemporaryDirectory",
        "max_output_bytes",
        "document.page_count",
        "ReportFlow PDF readiness probe",
    ):
        if required not in pdf_source:
            raise SystemExit(f"PDF conversion contract missing: {required}")
    preflight_source = read(ROOT / "scripts/production_preflight.py")
    for required in (
        "check_pdf_converter",
        "probe_pdf_converter",
        "object_store_encryption",
        "verify_encryption",
        "check_oidc_jwks",
        "oidc_jwks",
        "verify_runtime_database_privileges",
        "database_privileges",
        "count_raw_idempotency_keys",
        "idempotency_raw_keys",
        "idempotency_dual_write_window",
        "time bounded",
    ):
        if required not in preflight_source:
            raise SystemExit(f"production preflight contract missing: {required}")
    staging_smoke_source = read(ROOT / "scripts/staging_smoke.py")
    for required in ('"convert_pdf": True', '"application/pdf"', "pymupdf.open"):
        if required not in staging_smoke_source:
            raise SystemExit(f"PDF staging smoke contract missing: {required}")
    staging_fault_source = read(ROOT / "scripts/staging_fault_drill.py")
    for required in (
        'run_compose("stop", "worker")',
        'f"/api/v1/generation-jobs/{canceled_job_id}/cancel"',
        'canceled.get("canceled_at")',
        'repeated_cancel.get("canceled_at")',
        'headers={"Host": "invalid-host.reportflow.example"}',
        'oversized_multipart_stream(',
        'oversized_payload.get("code") != "REQUEST_BODY_TOO_LARGE"',
        'oversized.request.headers.get("Content-Length")',
    ):
        if required not in staging_fault_source:
            raise SystemExit(
                f"generation cancellation fault drill missing: {required}"
            )
    db_source = read(ROOT / "src/reportflow/db.py")
    if 'EXPECTED_SCHEMA_REVISION = "0011_idempotency_digest"' not in db_source:
        raise SystemExit("application schema head does not include idempotency digests")
    for required in (
        "RUNTIME_TABLE_PRIVILEGE_POLICY",
        "IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY",
        "apply_database_role_grants",
        "verify_identity_provisioner_database_privileges",
        "verify_runtime_database_privileges",
        "has_table_privilege",
        "rolbypassrls",
    ):
        if required not in db_source:
            raise SystemExit(f"database least-privilege contract missing: {required}")
    migration_config = read(ROOT / "migrations/env.py")
    if "DatabaseMigrationSettings" not in migration_config or "get_settings" in migration_config:
        raise SystemExit("Alembic must load only isolated migration settings")
    migration_entrypoint = read(ROOT / "scripts/migrate_database.py")
    for required in (
        'command.upgrade(alembic_config, "head")',
        "apply_database_role_grants",
        "DATABASE_MIGRATION_AND_GRANTS_OK",
    ):
        if required not in migration_entrypoint:
            raise SystemExit(f"migration grant reconciliation missing: {required}")
    role_bootstrap = read(ROOT / "deploy/postgres/roles.sql.example")
    for required in (
        "reportflow_migration",
        "reportflow_runtime",
        "reportflow_provisioner",
        "reportflow_backup",
        "NOSUPERUSER",
        "NOBYPASSRLS",
        "REVOKE CREATE, TEMPORARY",
    ):
        if required not in role_bootstrap:
            raise SystemExit(f"database role bootstrap missing: {required}")
    repository_source = read(ROOT / "src/reportflow/repositories.py")
    for required in (
        "_template_version_lock_statement",
        "_tenant_capacity_lock_statement",
        ".with_for_update(of=TemplateVersion)",
        "Keep append-only audit tables write-only",
    ):
        if required not in repository_source:
            raise SystemExit(f"database least-privilege repository contract missing: {required}")
    for required in (
        "store_raw_idempotency_keys",
        "idempotency_key_digest=idempotency_digest",
        "GenerationJob.idempotency_key_digest.is_(None)",
        "digest_idempotency_key(idempotency_key)",
        "raw_idempotency_write_expires_at",
        "IdempotencyMigrationWindowExpired",
        "_raw_idempotency_key_for_storage",
    ):
        if required not in repository_source:
            raise SystemExit(f"idempotency repository contract missing: {required}")
    idempotency_source = read(ROOT / "src/reportflow/idempotency.py")
    for required in (
        r'IDEMPOTENCY_DIGEST_DOMAIN = b"reportflow-idempotency-v1\x00"',
        "value != value.strip()",
        'key.encode("utf-8")',
    ):
        if required not in idempotency_source:
            raise SystemExit(f"idempotency digest contract missing: {required}")
    cleanup_source = read(ROOT / "src/reportflow/artifact_cleanup.py")
    for required in (
        "claim_expired_artifacts",
        "renew_artifact_cleanup_claim",
        "release_artifact_cleanup_claim",
        "claim_expired_unreferenced",
        "renew_cleanup_claim",
        "claim_token=claim_token",
        'labels("claim_lost")',
    ):
        if required not in cleanup_source:
            raise SystemExit(f"retention cleanup fencing missing: {required}")
    runbook = read(ROOT / "docs/OPERATIONS_RUNBOOK.md")
    for required in (
        "reportflow-release/manifests/migration-job.yaml",
        "reportflow-migrate-<source-prefix>",
        "0010",
        "cleanup_claim_token",
        "--action revoke",
        "--request-id",
        "identity.membership.revoked",
        "REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE=digest",
        "idempotency_raw_keys=passed",
        "当前仓库未获该授权",
        "REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID",
        "REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT",
        "最长 24 小时",
        "REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5",
        "REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1",
        "业务 S3 读写的 60 秒 read timeout 不得复用于 readiness",
        "API dependencies unavailable 告警",
    ):
        if required not in runbook:
            raise SystemExit(f"production rollout runbook missing: {required}")
    if "kubectl apply -k deploy/kubernetes/base" in runbook:
        raise SystemExit("runbook must not deploy the fail-closed Kubernetes base directly")
    runtime_source = read(ROOT / "src/reportflow/runtime.py")
    for required in (
        "database_statement_timeout_ms",
        "database_lock_timeout_ms",
        "database_idle_transaction_timeout_ms",
        "idempotency_key_storage_mode",
        "store_raw_idempotency_keys",
        "idempotency_dual_write_expires_at",
        "raw_idempotency_write_expires_at",
    ):
        if required not in runtime_source:
            raise SystemExit(f"runtime PostgreSQL timeout contract missing: {required}")
    api_source = read(ROOT / "src/reportflow/production_api.py")
    for required in (
        "SQLAlchemyError",
        "StarletteHTTPException",
        "normalized_request_host",
        "spool_multipart_body",
        "tempfile.SpooledTemporaryFile",
        "max_files=1",
        "max_fields=0",
        "max_fields=1",
        "max_part_size=configured_settings.max_multipart_form_field_bytes",
        "upload_spool.close()",
        "UPLOAD_CAPACITY_EXCEEDED",
        "REQUEST_BODY_TIMEOUT",
        "Strict-Transport-Security",
        "HTTP_BOUNDARY_REJECTIONS",
        "DATABASE_UNAVAILABLE",
        '"Retry-After": "5"',
        "identity_provider_unavailable",
        "security.authentication_unavailable",
        "AuthUnavailable",
        "deepseek_max_concurrent_requests",
        "deepseek_acquire_timeout_seconds",
        "deepseek_circuit_failure_threshold",
        "deepseek_circuit_open_seconds",
        'generation-jobs/{job_id}/cancel',
        "runtime.jobs.cancel",
        'action="generation.canceled"',
        "require_role_or_403(\n        request: Request",
        'await require_role_or_403(request, user, "editor")',
    ):
        if required not in api_source:
            raise SystemExit(f"database API failure contract missing: {required}")
    timeout_drill = read(ROOT / "scripts/postgres_timeout_drill.py")
    for required in (
        '!= "staging"',
        'url.query.get("ssl") != "verify-full"',
        "statement_timeout",
        "lock_timeout",
        "pg_advisory_lock",
    ):
        if required not in timeout_drill:
            raise SystemExit(f"PostgreSQL timeout drill contract missing: {required}")
    backup_bundle_source = read(ROOT / "scripts/backup_bundle.py")
    for required in (
        'BUNDLE_FORMAT = "reportflow-backup-bundle-v2"',
        "Ed25519PrivateKey",
        "Ed25519PublicKey",
        "InvalidSignature",
        "O_NOFOLLOW",
        "os.link",
        "--private-key-file",
        "--public-key-file",
        "--expected-key-id",
    ):
        if required not in backup_bundle_source:
            raise SystemExit(f"signed backup bundle contract missing: {required}")
    release_bundle_source = read(ROOT / "scripts/release_bundle.py")
    for required in (
        'BUNDLE_FORMAT = "reportflow-release-bundle-v1"',
        "PLACEHOLDER_IMAGE",
        "validate_immutable_image",
        "Ed25519PrivateKey",
        "Ed25519PublicKey",
        "InvalidSignature",
        "EXPECTED_SCHEMA_REVISION",
        '"reportflow.io/image-digest"',
        '"reportflow.io/source-revision"',
        "_verify_rendered_workload",
        "_verify_workload_secret_boundary",
        "WORKLOAD_SECRET_BOUNDARIES",
        "release bundle 包含未签名或缺失文件",
        "--expected-image",
        "--expected-source-revision",
        "--expected-key-id",
    ):
        if required not in release_bundle_source:
            raise SystemExit(f"signed release bundle contract missing: {required}")
    if not (ROOT / "tests/test_release_bundle.py").is_file():
        raise SystemExit("signed release bundle regression tests are missing")
    if "PGSSLROOTCERT: /etc/ssl/certs/ca-certificates.crt" not in configmap:
        raise SystemExit("production PostgreSQL CA trust path is missing")
    kubernetes_readme = read(ROOT / "deploy/kubernetes/README.md")
    for required in (
        "?ssl=verify-full",
        "rediss://",
        "postgres_timeout_drill.py",
        "reportflow.invalid",
        "scripts/release_bundle.py",
        "docs/RELEASE_ARTIFACTS.md",
        "reportflow-migration",
        "database_privileges=passed",
        "deploy/postgres",
        "REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5",
        "REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS",
        "one total attempt",
    ):
        if required not in kubernetes_readme:
            raise SystemExit(f"Kubernetes secure transport/release example missing: {required}")
    release_documentation = read(ROOT / "docs/RELEASE_ARTIFACTS.md")
    for required in (
        "registry manifest digest",
        "不能把本地 Docker image ID 当作 registry manifest digest",
        "RELEASE_BUNDLE_VERIFY_OK",
        "Secret Manager",
        "imageID",
    ):
        if required not in release_documentation:
            raise SystemExit(f"immutable release documentation missing: {required}")
    env_example = read(ROOT / ".env.example")
    for required in (
        "REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5",
        "REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1",
    ):
        if required not in env_example:
            raise SystemExit(f"readiness example configuration missing: {required}")
    config_source = read(ROOT / "src/reportflow/config.py")
    for required in (
        "max_generation_image_bytes_per_job",
        "document_render_memory_bytes",
        "document_render_timeout_seconds",
        "pdf_conversion_enabled",
        "pdf_converter_path",
        "s3_server_side_encryption",
        "s3_kms_key_id",
        "s3_bucket_key_enabled",
        "s3_require_versioning",
        "oidc_jwks_cache_seconds",
        "oidc_jwks_min_refresh_interval_seconds",
        "oidc_jwks_lock_timeout_seconds",
        "oidc_leeway_seconds",
        "deepseek_max_concurrent_requests",
        "deepseek_acquire_timeout_seconds",
        "deepseek_circuit_failure_threshold",
        "deepseek_circuit_open_seconds",
        "idempotency_key_storage_mode",
        "idempotency_dual_write_approved",
        "idempotency_dual_write_approval_id",
        "idempotency_dual_write_expires_at",
        "readiness_timeout_seconds",
        "s3_healthcheck_timeout_seconds",
        "S3 健康检查最坏连接与读取时间必须低于 readiness 总超时",
        "幂等键双写迁移窗口必须有显式审批",
        "幂等键双写迁移窗口最长为 24 小时",
    ):
        if required not in config_source:
            raise SystemExit(f"production setting missing: {required}")
    if '.get("Idempotency-Key") or "").strip()' in api_source:
        raise SystemExit("API must reject ambiguous idempotency keys without trimming")
    if "validate_idempotency_key" not in api_source:
        raise SystemExit("API idempotency boundary validator missing")
    for required in (
        "IdempotencyMigrationWindowExpired",
        "IDEMPOTENCY_MIGRATION_WINDOW_EXPIRED",
        "IDEMPOTENCY_DUAL_WRITE_REJECTIONS",
        "IDEMPOTENCY_DUAL_WRITE_DEADLINE",
    ):
        if required not in api_source:
            raise SystemExit(f"idempotency API expiry contract missing: {required}")
    readiness_source = read(ROOT / "src/reportflow/readiness.py")
    for required in (
        "SingleFlightReadinessProbe",
        "asyncio.wait",
        "asyncio.shield",
        "ReadinessDependencyError",
        "ReadinessProbeTimeout",
    ):
        if required not in readiness_source:
            raise SystemExit(f"API readiness single-flight contract missing: {required}")
    for required in (
        "SingleFlightReadinessProbe",
        "API_DEPENDENCY_READY",
        "API_READINESS_CHECKS",
        "API_READINESS_DURATION",
        "ReadinessProbeTimeout",
        "ReadinessDependencyError",
    ):
        if required not in api_source:
            raise SystemExit(f"bounded API readiness contract missing: {required}")
    metrics_source = read(ROOT / "src/reportflow/metrics.py")
    for required in (
        "reportflow_idempotency_dual_write_deadline_seconds",
        "reportflow_idempotency_dual_write_rejections_total",
        "reportflow_api_dependency_ready",
        "reportflow_api_readiness_checks_total",
        "reportflow_api_readiness_duration_seconds",
    ):
        if required not in metrics_source:
            raise SystemExit(f"required metric missing: {required}")
    llm_source = read(ROOT / "src/reportflow/llm_refiner.py")
    for required in (
        "refine_with_outcome",
        "_semaphore",
        "_circuit_open_until",
        "asyncio.timeout",
        "fallback_capacity",
        "fallback_circuit",
        "fallback_timeout",
        "refined_by_id.get",
    ):
        if required not in llm_source:
            raise SystemExit(f"DeepSeek fail-open resilience contract missing: {required}")
    api_server_source = read(ROOT / "src/reportflow/api_server.py")
    for required in (
        "proxy_headers=False",
        "server_header=False",
        "limit_concurrency=settings.api_limit_concurrency",
        "backlog=settings.api_backlog",
        "timeout_keep_alive=settings.api_timeout_keep_alive_seconds",
        "timeout_graceful_shutdown=settings.api_graceful_shutdown_seconds",
        "h11_max_incomplete_event_size=settings.api_h11_max_incomplete_event_bytes",
        "workers=1",
    ):
        if required not in api_server_source:
            raise SystemExit(f"bounded Uvicorn configuration missing: {required}")
    agent_source = read(ROOT / "src/reportflow/agent/orchestrator.py")
    for required in (
        "refine_with_outcome",
        'source = "rules+llm"',
        'source = "rules+agent" if accepted else "rules"',
        'source = "rules"',
        "planner_unavailable",
        "tool_budget_exhausted",
        "agent_plan_rejected",
    ):
        if required not in agent_source:
            raise SystemExit(
                f"truthful Agent suggestion source contract missing: {required}"
            )
    service_contracts = {
        ROOT / "src/reportflow/production_service.py": (
            "suggestions_with_agent",
            "result.suggestion_source",
        ),
        ROOT / "src/reportflow/service.py": (
            "suggest_fields_with_agent",
            "result.suggestion_source",
        ),
    }
    for service_path, required_contracts in service_contracts.items():
        service_source = read(service_path)
        for required in required_contracts:
            if required not in service_source:
                raise SystemExit(
                    f"truthful suggestion source contract missing in {service_path}: {required}"
                )
    auth_source = read(ROOT / "src/reportflow/auth.py")
    for required in (
        "AuthUnavailable",
        "_jwks_lock",
        "_last_forced_refresh",
        "_jwks_unavailable_until",
        "oidc_jwks_min_refresh_interval_seconds",
        "get_signing_keys(refresh=True)",
        'algorithm_name", None) != algorithm',
    ):
        if required not in auth_source:
            raise SystemExit(f"OIDC JWKS runtime contract missing: {required}")
    identity_validation_source = read(
        ROOT / "src/reportflow/identity_validation.py"
    )
    for required in (
        "validate_tenant_id",
        "validate_subject",
        "_has_control_characters",
    ):
        if required not in identity_validation_source:
            raise SystemExit(f"shared identity validation missing: {required}")
    provision_source = read(ROOT / "scripts/provision_identity.py")
    identity_consumers = (
        ("OIDC", auth_source),
        ("provisioner", provision_source),
    )
    for source_name, source in identity_consumers:
        for required in ("validate_tenant_id", "validate_subject"):
            if required not in source:
                raise SystemExit(
                    f"{source_name} does not use shared identity validation: {required}"
                )
    storage_source = read(ROOT / "src/reportflow/storage.py")
    for required in (
        "ServerSideEncryption",
        "SSEKMSKeyId",
        "BucketKeyEnabled",
        "_verify_encryption_response",
        "_rollback_failed_write",
        "system/security-probes/",
        "get_bucket_versioning",
        "require_versioning",
        'arguments["VersionId"] = version_id',
        'head_arguments["VersionId"] = version_id',
        'delete_arguments["VersionId"] = version_id',
        "healthcheck_client",
        'retries={"total_max_attempts": 1, "mode": "standard"}',
    ):
        if required not in storage_source:
            raise SystemExit(
                f"S3 server-side encryption contract missing: {required}"
            )
    for required in ("memory: 2Gi", 'cpu: "2"'):
        if required not in worker_deployment:
            raise SystemExit(f"Worker resource limit missing: {required}")
    queue_source = read(ROOT / "src/reportflow/queue.py")
    for required in ('["verify-full"]', 'scheme != "rediss"'):
        if required not in config_source:
            raise SystemExit(f"production transport fail-closed contract missing: {required}")
    for required in ('ssl_cert_reqs="required"', "ssl_check_hostname=True"):
        if required not in queue_source:
            raise SystemExit(f"Redis TLS verification contract missing: {required}")
    validate_kubernetes_network_contract(ROOT)

    print("SUPPLY_CHAIN_POLICY_OK")


if __name__ == "__main__":
    main()
