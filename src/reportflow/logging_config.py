from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO


SAFE_CONTEXT_FIELDS = (
    "request_id",
    "job_id",
    "resource_id",
    "artifact_id",
    "outbox_id",
    "error_code",
    "context",
)


class JsonLogFormatter(logging.Formatter):
    """JSON formatter that never serializes arbitrary LogRecord extras."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in SAFE_CONTEXT_FIELDS:
            value = getattr(record, field, None)
            if isinstance(value, (str, int, float, bool)) and value != "":
                payload[field] = value
        if record.exc_info and record.exc_info[0] is not None:
            frames = []
            traceback = record.exc_info[2]
            while traceback is not None:
                frame = traceback.tb_frame
                frames.append(
                    {
                        "file": Path(frame.f_code.co_filename).name,
                        "line": traceback.tb_lineno,
                        "function": frame.f_code.co_name,
                    }
                )
                traceback = traceback.tb_next
            payload["exception"] = {
                "type": record.exc_info[0].__name__,
                "frames": frames,
            }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(
    level: str,
    *,
    json_logs: bool,
    stream: TextIO | None = None,
) -> None:
    handler = logging.StreamHandler(stream or sys.stdout)
    if json_logs:
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        handlers=[handler],
        force=True,
    )
