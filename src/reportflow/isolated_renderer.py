from __future__ import annotations

import io
import multiprocessing as mp
import time
import zipfile
from collections.abc import Mapping
from typing import Any

from .errors import (
    ArtifactValidationError,
    DocumentRenderTimeout,
    TemplateValidationError,
)
from .image_assets import ImageReplacement
from .models import DocumentBlock, FieldAnnotation, FillSummary
from .process_limits import apply_process_resource_limits
from .renderer import convert_docx_to_pdf, fill_docx


def _validate_output(content: bytes, convert_pdf: bool, max_artifact_bytes: int) -> None:
    if len(content) > max_artifact_bytes:
        raise ArtifactValidationError("生成产物超过大小限制")
    if convert_pdf:
        if not content.startswith(b"%PDF"):
            raise ArtifactValidationError("PDF 产物格式校验失败")
        return
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
            if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                raise ArtifactValidationError("DOCX 产物结构校验失败")
    except ArtifactValidationError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ArtifactValidationError("DOCX 产物格式校验失败") from exc


def _render_child(connection, args: Mapping[str, Any]) -> None:
    try:
        apply_process_resource_limits(
            float(args["timeout_seconds"]),
            int(args["memory_limit_bytes"]),
        )
        blocks = [DocumentBlock.model_validate(item) for item in args["blocks"]]
        annotations = [
            FieldAnnotation.model_validate(item) for item in args["annotations"]
        ]
        replacements = {
            str(key): ImageReplacement(**value)
            for key, value in dict(args["image_replacements"]).items()
        }
        filled, summary = fill_docx(
            args["content"],
            blocks,
            annotations,
            dict(args["form_data"]),
            replacements,
        )
        convert_pdf = bool(args["convert_pdf"])
        content = (
            convert_docx_to_pdf(
                filled,
                converter_path=str(args["pdf_converter_path"]),
                timeout_seconds=float(args["timeout_seconds"]),
                max_output_bytes=int(args["max_artifact_bytes"]),
            )
            if convert_pdf
            else filled
        )
        _validate_output(content, convert_pdf, int(args["max_artifact_bytes"]))
        connection.send(
            (
                "ok",
                {
                    "content": content,
                    "summary": summary.model_dump(mode="json"),
                },
            )
        )
    except (ArtifactValidationError, TemplateValidationError) as exc:
        connection.send(("validation", str(exc)))
    except BaseException:  # noqa: BLE001
        connection.send(("error", "报告生成失败"))
    finally:
        connection.close()


def _terminate_process(process) -> None:
    if process.is_alive():
        process.terminate()
    process.join(timeout=2.0)
    if process.is_alive() and hasattr(process, "kill"):
        process.kill()
        process.join(timeout=2.0)


def _model_dump(value: Any) -> Any:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def render_document_isolated(
    content: bytes,
    blocks: list[Any],
    annotations: list[Any],
    form_data: dict[str, Any],
    image_replacements: dict[str, ImageReplacement],
    *,
    convert_pdf: bool,
    max_artifact_bytes: int,
    memory_limit_bytes: int,
    timeout_seconds: float,
    pdf_converter_path: str = "/usr/bin/soffice",
) -> tuple[bytes, FillSummary]:
    """Render untrusted document content in a killable, resource-limited child."""
    if timeout_seconds <= 0:
        raise ValueError("document render timeout must be positive")
    if memory_limit_bytes <= 0:
        raise ValueError("document render memory limit must be positive")
    if max_artifact_bytes <= 0:
        raise ValueError("artifact size limit must be positive")
    context = mp.get_context("spawn")
    parent_connection, child_connection = context.Pipe(duplex=False)
    process = context.Process(
        target=_render_child,
        args=(
            child_connection,
            {
                "content": content,
                "blocks": [_model_dump(item) for item in blocks],
                "annotations": [_model_dump(item) for item in annotations],
                "form_data": form_data,
                "image_replacements": {
                    key: {
                        "content": value.content,
                        "content_type": value.content_type,
                        "sha256": value.sha256,
                    }
                    for key, value in image_replacements.items()
                },
                "convert_pdf": convert_pdf,
                "max_artifact_bytes": max_artifact_bytes,
                "memory_limit_bytes": memory_limit_bytes,
                "timeout_seconds": timeout_seconds,
                "pdf_converter_path": pdf_converter_path,
            },
        ),
        daemon=True,
    )
    started = time.monotonic()
    try:
        process.start()
    except Exception:
        child_connection.close()
        parent_connection.close()
        raise
    child_connection.close()
    try:
        remaining = max(0.0, timeout_seconds - (time.monotonic() - started))
        if not parent_connection.poll(remaining):
            _terminate_process(process)
            raise DocumentRenderTimeout("文档生成超时")
        try:
            result, payload = parent_connection.recv()
        except (EOFError, OSError) as exc:
            raise ArtifactValidationError("文档生成子进程异常退出") from exc
    finally:
        parent_connection.close()
        process.join(timeout=1.0)
        if process.is_alive():
            _terminate_process(process)
    if result == "validation":
        raise ArtifactValidationError(str(payload))
    if result != "ok" or not isinstance(payload, dict):
        raise ArtifactValidationError("文档生成失败")
    output = payload.get("content")
    if not isinstance(output, bytes):
        raise ArtifactValidationError("文档生成结果无效")
    _validate_output(output, convert_pdf, max_artifact_bytes)
    return output, FillSummary.model_validate(payload.get("summary"))
