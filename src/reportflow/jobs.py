from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed_retryable = "failed_retryable"
    failed_final = "failed_final"
    canceled = "canceled"


class JobKind(str, Enum):
    generate_report = "generate_report"


PUBLIC_JOB_ERROR_MESSAGES = {
    "GENERATION_CANCELED": "生成任务已取消",
    "GENERATION_INPUT_INVALID": "生成输入未通过校验",
    "GENERATION_OUTPUT_INVALID": "生成结果未通过安全校验",
    "GENERATION_FAILED": "报告生成失败，请稍后重试",
}

_PUBLIC_ERROR_STATUSES = {
    JobStatus.failed_retryable.value,
    JobStatus.failed_final.value,
    JobStatus.canceled.value,
}


def public_job_error(
    status: JobStatus | str,
    error_code: str | None,
) -> tuple[str | None, str | None]:
    """Map internal persistence details to the stable public API error catalog."""
    normalized_status = status.value if isinstance(status, JobStatus) else str(status)
    if normalized_status not in _PUBLIC_ERROR_STATUSES:
        return None, None
    if normalized_status == JobStatus.canceled.value:
        return "GENERATION_CANCELED", PUBLIC_JOB_ERROR_MESSAGES["GENERATION_CANCELED"]
    normalized_code = (
        error_code
        if error_code in {
            "GENERATION_INPUT_INVALID",
            "GENERATION_OUTPUT_INVALID",
            "GENERATION_FAILED",
        }
        else "GENERATION_FAILED"
    )
    return normalized_code, PUBLIC_JOB_ERROR_MESSAGES[normalized_code]


class JobMessage(BaseModel):
    message_id: str
    job_id: str
    kind: JobKind = JobKind.generate_report
    enqueued_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    attempt: int = 0


def new_job_id() -> str:
    return str(uuid4())
