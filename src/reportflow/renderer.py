from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from docx import Document

from .errors import TemplateValidationError
from .image_assets import ImageReplacement
from .models import FieldAnnotation, FillSummary

logger = logging.getLogger(__name__)
XML_SPACE_ATTR = "{http://www.w3.org/XML/1998/namespace}space"


def probe_pdf_converter(converter_path: str | Path, timeout_seconds: float = 15.0) -> None:
    path = Path(converter_path)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError("PDF 转换器不可执行")
    document = Document()
    document.add_paragraph("ReportFlow PDF readiness probe")
    source = io.BytesIO()
    document.save(source)
    convert_docx_to_pdf(
        source.getvalue(),
        converter_path=path,
        timeout_seconds=timeout_seconds,
        max_output_bytes=5 * 1024 * 1024,
    )


def _text_nodes(element):
    return [
        node
        for node in element.iter()
        if node.tag.endswith("}t") and node.tag.startswith("{")
    ]


def _set_text_node(node, value: str) -> None:
    node.text = value
    if value != value.strip() or "  " in value or "\n" in value or "\t" in value:
        node.set(XML_SPACE_ATTR, "preserve")
    else:
        node.attrib.pop(XML_SPACE_ATTR, None)


def _replace_text_preserving_xml(element, text: str) -> bool:
    nodes = _text_nodes(element)
    if not nodes:
        return False
    _set_text_node(nodes[0], text)
    for node in nodes[1:]:
        _set_text_node(node, "")
    return True


def _set_paragraph_text(paragraph, text: str) -> None:
    if not _replace_text_preserving_xml(paragraph._p, text):
        paragraph.add_run(text)


def _set_cell_text(cell, text: str) -> None:
    if not _replace_text_preserving_xml(cell._tc, text):
        cell.add_paragraph(text)


def _replace_named_value(original: str, value: str, label: str) -> str | None:
    compact = re.sub(r"\s+", "", (label or "").strip())
    if not compact:
        return None
    label_pattern = r"\s*".join(re.escape(char) for char in compact)
    match = re.search(
        rf"(?P<prefix>{label_pattern}\s*[：:]\s*)(?P<value>.*?)(?=(\s+[^：:\r\n]{{1,30}}\s*[：:])|$)",
        original,
    )
    if not match:
        return None
    return original[: match.start("value")] + value + original[match.end("value") :]


def apply_replace_mode(original_text: str, value: Any, replace_mode: str, field_label: str = "") -> str:
    value_text = "" if value is None else str(value)
    if replace_mode == "whole_block":
        return value_text
    if replace_mode == "append":
        return original_text + value_text
    named = _replace_named_value(original_text, value_text, field_label)
    if named is not None:
        return named
    for separator in ("：", ":"):
        if separator in original_text:
            return original_text.split(separator, 1)[0] + separator + value_text
    return value_text


def _as_annotation(value: FieldAnnotation | dict) -> FieldAnnotation:
    return value if isinstance(value, FieldAnnotation) else FieldAnnotation.model_validate(value)


def fill_docx(
    docx_bytes: bytes,
    blocks: list[dict] | list[Any],
    annotations: list[FieldAnnotation | dict],
    form_data: dict[str, Any],
    image_replacements: dict[str, ImageReplacement] | None = None,
) -> tuple[bytes, FillSummary]:
    """Fill form values into the original DOCX while retaining its XML structure."""
    document = Document(io.BytesIO(docx_bytes))
    block_by_id = {item["block_id"] if isinstance(item, dict) else item.block_id: item for item in blocks}
    block_by_uid = {
        (item.get("block_uid") if isinstance(item, dict) else item.block_uid): item
        for item in blocks
        if (item.get("block_uid") if isinstance(item, dict) else item.block_uid)
    }
    annotations_by_block: dict[str, list[FieldAnnotation]] = {}
    for raw in annotations:
        annotation = _as_annotation(raw)
        block = block_by_uid.get(annotation.block_uid) if annotation.block_uid else None
        if block is None:
            block = block_by_id.get(annotation.block_id)
        if block is None:
            continue
        block_id = block.get("block_id") if isinstance(block, dict) else block.block_id
        annotations_by_block.setdefault(block_id, []).append(annotation)

    details: list[dict[str, Any]] = []
    filled_count = 0
    skipped_count = 0

    replaced_relations: dict[str, str] = {}
    for raw_block in blocks:
        block_type = raw_block.get("block_type") if isinstance(raw_block, dict) else raw_block.block_type.value
        if block_type != "image":
            continue
        block_id = raw_block.get("block_id") if isinstance(raw_block, dict) else raw_block.block_id
        rel_id = raw_block.get("image_rel_id") if isinstance(raw_block, dict) else raw_block.image_rel_id
        candidates = annotations_by_block.get(block_id, [])
        if not candidates:
            continue
        annotation = candidates[0]
        if annotation.field_key not in form_data or form_data[annotation.field_key] is None:
            skipped_count += 1
            details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "skipped_no_value"})
            continue
        replacement = (image_replacements or {}).get(annotation.field_key)
        if replacement is None:
            raise TemplateValidationError(f"图片字段 {annotation.field_key} 缺少已校验的资产")
        if not rel_id:
            raise TemplateValidationError(f"图片 block {block_id} 缺少关系标识")
        part = document.part.related_parts.get(rel_id)
        if part is None:
            raise TemplateValidationError(f"图片 block {block_id} 的关系不存在")
        target_type = (getattr(part, "content_type", "") or "").lower()
        if target_type != replacement.content_type:
            raise TemplateValidationError(
                f"图片字段 {annotation.field_key} 的图片类型不能从 {target_type} 替换为 {replacement.content_type}"
            )
        previous_hash = replaced_relations.get(rel_id)
        if previous_hash is not None and previous_hash != replacement.sha256:
            raise TemplateValidationError(f"图片关系 {rel_id} 被不同资产重复替换")
        if previous_hash is None:
            part._blob = replacement.content
            replaced_relations[rel_id] = replacement.sha256
        filled_count += 1
        details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "filled"})

    paragraph_index = 0
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        paragraph_index += 1
        block_id = f"p_{paragraph_index:03d}"
        candidates = annotations_by_block.get(block_id, [])
        if not candidates:
            continue
        annotation = candidates[0]
        if annotation.field_key not in form_data or form_data[annotation.field_key] is None:
            skipped_count += 1
            details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "skipped_no_value"})
            continue
        new_text = apply_replace_mode(
            paragraph.text,
            form_data[annotation.field_key],
            annotation.replace_mode.value,
            annotation.field_label,
        )
        _set_paragraph_text(paragraph, new_text)
        filled_count += 1
        details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "filled"})

    table_index = 0
    for table in document.tables:
        table_index += 1
        for row_index, row in enumerate(table.rows, start=1):
            for col_index, cell in enumerate(row.cells, start=1):
                if not cell.text.strip():
                    continue
                block_id = f"t_{table_index:03d}_r{row_index}_c{col_index}"
                candidates = annotations_by_block.get(block_id, [])
                if not candidates:
                    continue
                annotation = candidates[0]
                if annotation.field_key not in form_data or form_data[annotation.field_key] is None:
                    skipped_count += 1
                    details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "skipped_no_value"})
                    continue
                new_text = apply_replace_mode(
                    cell.text,
                    form_data[annotation.field_key],
                    annotation.replace_mode.value,
                    annotation.field_label,
                )
                _set_cell_text(cell, new_text)
                filled_count += 1
                details.append({"block_id": block_id, "field_key": annotation.field_key, "status": "filled"})

    output = io.BytesIO()
    document.save(output)
    return output.getvalue(), FillSummary(filled_count=filled_count, skipped_count=skipped_count, details=details)


def _validate_pdf_bytes(content: bytes) -> None:
    if not content.startswith(b"%PDF"):
        raise RuntimeError("PDF 转换产物格式无效")
    try:
        import pymupdf as fitz

        with fitz.open(stream=content, filetype="pdf") as document:
            if document.page_count < 1:
                raise RuntimeError("PDF 转换产物没有页面")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("PDF 转换产物无法解析") from exc


def convert_docx_to_pdf(
    docx_bytes: bytes,
    *,
    converter_path: str | Path = "/usr/bin/soffice",
    timeout_seconds: float = 120.0,
    max_output_bytes: int = 250 * 1024 * 1024,
) -> bytes:
    """Convert DOCX with a bounded, headless LibreOffice subprocess."""
    converter = Path(converter_path)
    if not converter.is_absolute():
        raise RuntimeError("PDF 转换器路径必须是绝对路径")
    if timeout_seconds <= 0 or max_output_bytes <= 0:
        raise ValueError("PDF 转换资源限制必须为正数")
    try:
        with tempfile.TemporaryDirectory(prefix="reportflow-pdf-") as temporary:
            workdir = Path(temporary)
            source_path = workdir / "input.docx"
            output_path = workdir / "input.pdf"
            profile_path = workdir / "profile"
            profile_path.mkdir(mode=0o700)
            source_path.write_bytes(docx_bytes)
            command = [
                str(converter),
                "--headless",
                "--nologo",
                "--nodefault",
                "--nolockcheck",
                "--norestore",
                f"-env:UserInstallation={profile_path.as_uri()}",
                "--convert-to",
                "pdf:writer_pdf_Export",
                "--outdir",
                str(workdir),
                str(source_path),
            ]
            completed = subprocess.run(
                command,
                cwd=workdir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=timeout_seconds,
            )
            if (
                completed.returncode != 0
                or not output_path.is_file()
                or output_path.is_symlink()
            ):
                raise RuntimeError("PDF 转换器执行失败")
            output_size = output_path.stat().st_size
            if output_size <= 0 or output_size > max_output_bytes:
                raise RuntimeError("PDF 转换产物大小无效")
            content = output_path.read_bytes()
            if len(content) != output_size:
                raise RuntimeError("PDF 转换产物读取不完整")
            _validate_pdf_bytes(content)
            return content
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("PDF 转换超时") from exc
    except RuntimeError:
        raise
    except (OSError, ValueError) as exc:
        logger.warning(
            "DOCX to PDF conversion failed",
            extra={"error_code": type(exc).__name__},
        )
        raise RuntimeError("当前环境无法将 DOCX 转为 PDF") from exc
