#!/usr/bin/env python3
"""Exercise dependency outage and worker recovery against Docker Compose staging."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import subprocess
import time
from collections.abc import Callable
from typing import Any

import httpx
from docx import Document


DOCX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


def make_template() -> bytes:
    document = Document()
    document.add_paragraph("公司名称：旧公司")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def request_headers(tenant: str) -> dict[str, str]:
    token = os.getenv("REPORTFLOW_SMOKE_BEARER_TOKEN", "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {"X-ReportFlow-Demo-Tenant": tenant}


def json_response(response: httpx.Response, expected: int) -> dict[str, Any]:
    if response.status_code != expected:
        raise RuntimeError(
            f"{response.request.method} {response.request.url} returned "
            f"{response.status_code}: {response.text[:500]}"
        )
    if not response.content:
        return {}
    return response.json()


def value_for(field: dict[str, Any]) -> Any:
    field_type = field.get("field_type")
    if field_type == "number":
        return 1
    if field_type == "date":
        return "2026-01-01"
    if field_type == "select":
        options = field.get("options") or []
        if not options:
            raise RuntimeError(f"select field has no options: {field.get('field_key')}")
        return options[0]
    return "fault-drill"


def oversized_multipart_stream(
    boundary: str,
    content_bytes: int,
):
    yield (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="oversized.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    chunk = b"x" * (1024 * 1024)
    remaining = content_bytes
    while remaining:
        current = chunk[: min(len(chunk), remaining)]
        yield current
        remaining -= len(current)
    yield f"\r\n--{boundary}--\r\n".encode()


def run_compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], check=True)


def wait_until(
    description: str,
    predicate: Callable[[], bool],
    timeout: float,
    interval: float,
) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(interval)
    suffix = f": {last_error}" if last_error else ""
    raise TimeoutError(f"timed out waiting for {description}{suffix}")


def wait_ready(client: httpx.Client, expected: int) -> bool:
    try:
        return client.get("/health/ready").status_code == expected
    except httpx.HTTPError:
        return False


def wait_job(
    client: httpx.Client,
    job_path: str,
    headers: dict[str, str],
    expected_status: str,
    timeout: float,
    interval: float,
) -> dict[str, Any]:
    result: dict[str, Any] = {}

    def done() -> bool:
        nonlocal result
        result = json_response(client.get(job_path, headers=headers), 200)
        status = result.get("status")
        if status in {"failed_final", "canceled"}:
            raise RuntimeError(f"fault drill job failed: {status}")
        return status == expected_status

    wait_until(f"job {expected_status}", done, timeout, interval)
    return result


def create_job(client: httpx.Client, headers: dict[str, str]) -> tuple[str, str]:
    upload = json_response(
        client.post(
            "/api/v1/templates",
            headers=headers,
            files={"file": ("fault-drill.docx", make_template(), DOCX_CONTENT_TYPE)},
        ),
        201,
    )
    version_id = upload["template_version_id"]
    suggestions = json_response(
        client.get(
            f"/api/v1/templates/{version_id}/suggestions",
            headers=headers,
        ),
        200,
    )["suggestions"]
    if not suggestions:
        raise RuntimeError("fault drill template produced no suggestions")
    selected = suggestions[0]
    target = (selected.get("targets") or [None])[0]
    if not target:
        raise RuntimeError("fault drill suggestion has no target")
    annotation = {
        "block_id": target["block_id"],
        "block_uid": target.get("block_uid"),
        "field_key": selected["field_key"],
        "field_label": selected["field_label"],
        "field_type": selected["field_type"],
        "required": selected.get("required", False),
        "replace_mode": selected.get("replace_mode", "after_label"),
    }
    json_response(
        client.put(
            f"/api/v1/templates/{version_id}/annotations",
            headers={**headers, "Content-Type": "application/json"},
            json={"annotations": [annotation]},
        ),
        200,
    )
    job = json_response(
        client.post(
            "/api/v1/generation-jobs",
            headers={
                **headers,
                "Idempotency-Key": f"fault-drill-{time.time_ns()}",
                "Content-Type": "application/json",
            },
            json={
                "template_version_id": version_id,
                "form_data": {selected["field_key"]: value_for(selected)},
            },
        ),
        202,
    )
    return job["job_id"], selected["field_key"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--tenant", default="fault-drill")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--recovery-timeout", type=float, default=120.0)
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument("--image-limit-bytes", type=int, default=10 * 1024 * 1024)
    parser.add_argument("--multipart-overhead-bytes", type=int, default=1024 * 1024)
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    headers = request_headers(args.tenant)
    stopped: list[str] = []
    with httpx.Client(base_url=base_url, timeout=args.timeout) as client:
        try:
            json_response(client.get("/health/live"), 200)
            json_response(client.get("/health/ready"), 200)

            invalid_host = client.get(
                "/",
                headers={"Host": "invalid-host.reportflow.example"},
            )
            invalid_host_payload = json_response(invalid_host, 400)
            if invalid_host_payload.get("code") != "INVALID_HOST":
                raise RuntimeError("untrusted Host did not hit the stable boundary")
            if not invalid_host.headers.get("X-Request-ID"):
                raise RuntimeError("untrusted Host response has no request ID")

            boundary = f"reportflow-fault-{time.time_ns()}"
            oversized = client.post(
                "/api/v1/image-assets",
                content=oversized_multipart_stream(
                    boundary,
                    args.image_limit_bytes + args.multipart_overhead_bytes + 1,
                ),
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
            )
            oversized_payload = json_response(oversized, 413)
            if oversized_payload.get("code") != "REQUEST_BODY_TOO_LARGE":
                raise RuntimeError("chunked multipart did not hit the actual-byte limit")
            if oversized.request.headers.get("Content-Length") is not None:
                raise RuntimeError("boundary drill unexpectedly sent Content-Length")

            for service in ("redis", "minio"):
                run_compose("stop", service)
                stopped.append(service)
                wait_until(
                    f"{service} readiness failure",
                    lambda expected=503: wait_ready(client, expected),
                    timeout=30.0,
                    interval=1.0,
                )
                run_compose("start", service)
                stopped.remove(service)
                wait_until(
                    f"{service} readiness recovery",
                    lambda expected=200: wait_ready(client, expected),
                    timeout=60.0,
                    interval=1.0,
                )

            run_compose("stop", "worker")
            stopped.append("worker")
            time.sleep(2.0)

            canceled_job_id, _field_key = create_job(client, headers)
            canceled = json_response(
                client.post(
                    f"/api/v1/generation-jobs/{canceled_job_id}/cancel",
                    headers=headers,
                ),
                200,
            )
            if canceled.get("status") != "canceled" or not canceled.get("canceled_at"):
                raise RuntimeError("cancellation did not reach durable canceled state")
            repeated_cancel = json_response(
                client.post(
                    f"/api/v1/generation-jobs/{canceled_job_id}/cancel",
                    headers=headers,
                ),
                200,
            )
            if repeated_cancel.get("canceled_at") != canceled["canceled_at"]:
                raise RuntimeError("cancellation is not idempotent")

            job_id, _field_key = create_job(client, headers)
            queued = json_response(
                client.get(f"/api/v1/generation-jobs/{job_id}", headers=headers),
                200,
            )
            if queued.get("status") == "succeeded":
                raise RuntimeError("job completed while worker was stopped")
            if queued.get("status") not in {"queued", "running", "failed_retryable"}:
                raise RuntimeError(f"unexpected status while worker stopped: {queued.get('status')}")

            run_compose("start", "worker")
            stopped.remove("worker")
            job = wait_job(
                client,
                f"/api/v1/generation-jobs/{job_id}",
                headers,
                "succeeded",
                args.recovery_timeout,
                args.poll_interval,
            )
            artifact_id = job.get("artifact_id")
            if not artifact_id:
                raise RuntimeError("recovered job has no artifact")
            artifact = client.get(
                f"/api/v1/artifacts/{artifact_id}/download",
                headers=headers,
            )
            if artifact.status_code != 200:
                raise RuntimeError(f"recovered artifact returned {artifact.status_code}")
            if not artifact.content.startswith(b"PK"):
                raise RuntimeError("recovered artifact is not a DOCX")
            if artifact.headers.get("X-Artifact-SHA256") != hashlib.sha256(artifact.content).hexdigest():
                raise RuntimeError("recovered artifact checksum mismatch")
            if artifact.headers.get("Content-Length") != str(len(artifact.content)):
                raise RuntimeError("recovered artifact content length mismatch")
        finally:
            for service in reversed(stopped):
                try:
                    run_compose("start", service)
                except Exception:  # noqa: BLE001
                    pass

    print(
        f"FAULT_DRILL_OK canceled_job={canceled_job_id} "
        f"job={job_id} artifact={artifact_id}"
    )


if __name__ == "__main__":
    main()
