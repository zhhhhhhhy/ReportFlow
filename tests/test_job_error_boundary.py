from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from reportflow.production_api import _job_payload


def _job(*, status: str, error_code: str | None, error_message: str | None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id="job-1",
        status=status,
        template_version_id="template-1",
        attempts=1,
        artifact_id=None,
        error_code=error_code,
        error_message=error_message,
        canceled_at=now if status == "canceled" else None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.parametrize("status", ["queued", "running", "succeeded"])
def test_job_payload_ignores_stale_internal_errors_for_non_failure_statuses(status):
    payload = _job_payload(
        _job(
            status=status,
            error_code="INTERNAL",
            error_message="postgresql://secret",
        )
    )
    assert payload["error_code"] is None
    assert payload["error_message"] is None


@pytest.mark.parametrize(
    ("status", "stored_code", "expected_code", "expected_message"),
    [
        (
            "failed_retryable",
            "GENERATION_INPUT_INVALID",
            "GENERATION_INPUT_INVALID",
            "生成输入未通过校验",
        ),
        (
            "failed_final",
            "GENERATION_OUTPUT_INVALID",
            "GENERATION_OUTPUT_INVALID",
            "生成结果未通过安全校验",
        ),
        (
            "failed_final",
            "GENERATION_FAILED",
            "GENERATION_FAILED",
            "报告生成失败，请稍后重试",
        ),
        (
            "canceled",
            "GENERATION_CANCELED",
            "GENERATION_CANCELED",
            "生成任务已取消",
        ),
        (
            "canceled",
            "GENERATION_INPUT_INVALID",
            "GENERATION_CANCELED",
            "生成任务已取消",
        ),
        (
            "failed_final",
            "GENERATION_CANCELED",
            "GENERATION_FAILED",
            "报告生成失败，请稍后重试",
        ),
    ],
)
def test_job_payload_uses_stable_public_error_catalog(
    status,
    stored_code,
    expected_code,
    expected_message,
):
    payload = _job_payload(
        _job(
            status=status,
            error_code=stored_code,
            error_message="s3://internal/object",
        )
    )
    assert payload["error_code"] == expected_code
    assert payload["error_message"] == expected_message
    assert "internal" not in payload["error_message"]


def test_job_payload_fails_closed_for_unknown_persisted_error():
    payload = _job_payload(
        _job(
            status="failed_final",
            error_code="postgresql://user:password@db/internal",
            error_message="password=super-secret object=tenant/private-key",
        )
    )
    assert payload["error_code"] == "GENERATION_FAILED"
    assert payload["error_message"] == "报告生成失败，请稍后重试"
    assert "password" not in str(payload)
    assert "private-key" not in str(payload)
