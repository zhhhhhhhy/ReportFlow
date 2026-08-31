#!/usr/bin/env python3
"""Run the real HTTP upload -> annotate -> async generate -> download smoke flow."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import time
from typing import Any

import httpx
import pymupdf
from docx import Document


IMAGE_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def make_template() -> bytes:
    document = Document()
    document.add_paragraph("公司名称：旧公司")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "企业照片"
    table.cell(0, 1).paragraphs[0].add_run().add_picture(io.BytesIO(IMAGE_BYTES))
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def request_headers(tenant: str) -> dict[str, str]:
    token = os.getenv("REPORTFLOW_SMOKE_BEARER_TOKEN", "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {"X-ReportFlow-Demo-Tenant": tenant}


def expect(response: httpx.Response, expected: int) -> dict[str, Any]:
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
    return "staging-smoke"


def wait_for_job(client, headers, job_id, poll_interval, poll_timeout):
    deadline = time.monotonic() + poll_timeout
    while time.monotonic() < deadline:
        job = expect(
            client.get(f"/api/v1/generation-jobs/{job_id}", headers=headers),
            200,
        )
        if job["status"] == "succeeded":
            return job
        if job["status"] in {"failed_final", "canceled"}:
            raise RuntimeError(
                f"staging smoke job failed: {job['status']} "
                f"{job.get('error_code', '')}"
            )
        time.sleep(poll_interval)
    raise TimeoutError(f"staging smoke job did not finish: {job_id}")


def download_verified_artifact(client, headers, artifact_id):
    artifact = client.get(
        f"/api/v1/artifacts/{artifact_id}/download",
        headers=headers,
    )
    if artifact.status_code != 200:
        raise RuntimeError(f"artifact download returned {artifact.status_code}")
    expected_sha256 = hashlib.sha256(artifact.content).hexdigest()
    if artifact.headers.get("X-Artifact-SHA256") != expected_sha256:
        raise RuntimeError("downloaded artifact checksum header mismatch")
    if artifact.headers.get("Content-Length") != str(len(artifact.content)):
        raise RuntimeError("downloaded artifact content length mismatch")
    return artifact


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--tenant", default="staging-smoke")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    parser.add_argument("--poll-timeout", type=float, default=60.0)
    args = parser.parse_args()

    headers = request_headers(args.tenant)
    with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=args.timeout) as client:
        expect(client.get("/health/live"), 200)
        expect(client.get("/health/ready"), 200)

        upload = client.post(
            "/api/v1/templates",
            headers=headers,
            files={
                "file": (
                    "staging-smoke.docx",
                    make_template(),
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
        template = expect(upload, 201)
        version_id = template["template_version_id"]

        suggestions = expect(
            client.get(f"/api/v1/templates/{version_id}/suggestions", headers=headers),
            200,
        )["suggestions"]
        if not suggestions:
            raise RuntimeError("staging smoke template produced no suggestions")

        selected_text = next(
            (item for item in suggestions if item.get("field_type") != "image"),
            None,
        )
        selected_image = next(
            (item for item in suggestions if item.get("field_type") == "image"),
            None,
        )
        if not selected_text or not selected_image:
            raise RuntimeError("staging smoke template did not produce text and image suggestions")
        annotations = []
        for selected in (selected_text, selected_image):
            target = (selected.get("targets") or [None])[0]
            if not target:
                raise RuntimeError("staging smoke suggestion has no target")
            annotations.append({
                "block_id": target["block_id"],
                "block_uid": target.get("block_uid"),
                "field_key": selected["field_key"],
                "field_label": selected["field_label"],
                "field_type": selected["field_type"],
                "required": selected.get("required", False),
                "replace_mode": selected.get("replace_mode", "after_label"),
            })
        expect(
            client.put(
                f"/api/v1/templates/{version_id}/annotations",
                headers={**headers, "Content-Type": "application/json"},
                json={"annotations": annotations},
            ),
            200,
        )

        image_asset = expect(
            client.post(
                "/api/v1/image-assets",
                headers=headers,
                files={"file": ("smoke.png", IMAGE_BYTES, "image/png")},
            ),
            201,
        )
        form_data = {
            selected_text["field_key"]: value_for(selected_text),
            selected_image["field_key"]: {"asset_id": image_asset["asset_id"]},
        }
        job_response = client.post(
            "/api/v1/generation-jobs",
            headers={
                **headers,
                "Idempotency-Key": f"staging-smoke-{time.time_ns()}",
                "Content-Type": "application/json",
            },
            json={
                "template_version_id": version_id,
                "form_data": form_data,
            },
        )
        job = expect(job_response, 202)
        job_id = job["job_id"]

        job = wait_for_job(
            client,
            headers,
            job_id,
            args.poll_interval,
            args.poll_timeout,
        )

        artifact_id = job.get("artifact_id")
        if not artifact_id:
            raise RuntimeError("succeeded job has no artifact")
        artifact = download_verified_artifact(client, headers, artifact_id)
        if not artifact.content.startswith(b"PK"):
            raise RuntimeError("downloaded DOCX does not have ZIP signature")
        filled = Document(io.BytesIO(artifact.content))
        image_parts = [
            part for part in filled.part.related_parts.values()
            if getattr(part, "content_type", "") == "image/png"
        ]
        if not any(part.blob == IMAGE_BYTES for part in image_parts):
            raise RuntimeError("downloaded DOCX does not contain the uploaded image bytes")

        pdf_job = expect(
            client.post(
                "/api/v1/generation-jobs",
                headers={
                    **headers,
                    "Idempotency-Key": f"staging-smoke-pdf-{time.time_ns()}",
                    "Content-Type": "application/json",
                },
                json={
                    "template_version_id": version_id,
                    "form_data": form_data,
                    "convert_pdf": True,
                },
            ),
            202,
        )
        pdf_job_id = pdf_job["job_id"]
        pdf_job = wait_for_job(
            client,
            headers,
            pdf_job_id,
            args.poll_interval,
            args.poll_timeout,
        )
        pdf_artifact_id = pdf_job.get("artifact_id")
        if not pdf_artifact_id:
            raise RuntimeError("succeeded PDF job has no artifact")
        pdf_artifact = download_verified_artifact(
            client,
            headers,
            pdf_artifact_id,
        )
        if (
            pdf_artifact.headers.get("Content-Type", "").split(";", 1)[0]
            != "application/pdf"
        ):
            raise RuntimeError("downloaded PDF has an invalid content type")
        with pymupdf.open(stream=pdf_artifact.content, filetype="pdf") as pdf:
            if pdf.page_count < 1:
                raise RuntimeError("downloaded PDF has no pages")

    print(
        f"STAGING_SMOKE_OK version={version_id} docx_job={job_id} "
        f"docx_artifact={artifact_id} pdf_job={pdf_job_id} "
        f"pdf_artifact={pdf_artifact_id}"
    )


if __name__ == "__main__":
    main()
