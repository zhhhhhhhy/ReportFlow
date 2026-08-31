from __future__ import annotations

import hashlib
import io
import re
from collections.abc import Iterator

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from .models import BlockType, DocumentBlock, InlineField, ParsedDocument


def _iter_block_items(document: Document) -> Iterator[Paragraph | Table]:
    """Yield top-level paragraphs and tables in their original document order."""
    for child in document.element.body.iterchildren():
        if child.tag.endswith("}p"):
            yield Paragraph(child, document)
        elif child.tag.endswith("}tbl"):
            yield Table(child, document)


def _normalize_text(value: str | None) -> str:
    return " ".join((value or "").split())


def _stable_uid(data: dict) -> str:
    context = data.get("context") or {}
    raw = "|".join(
        [
            data.get("block_type", ""),
            _normalize_text(data.get("text")),
            _normalize_text(data.get("section_title")),
            str(data.get("table_index", "")),
            str(data.get("row_index", "")),
            str(data.get("col_index", "")),
            _normalize_text(context.get("left_label")),
            _normalize_text(context.get("top_label")),
            _normalize_text(context.get("previous_paragraph")),
            data.get("image_rel_id", "") or "",
            data.get("image_hash", "") or "",
        ]
    )
    return f"blk_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def _make_block(data: dict) -> DocumentBlock:
    data["block_uid"] = _stable_uid(data)
    return DocumentBlock.model_validate(data)


def is_heading_text(text: str) -> bool:
    return bool(re.match(r"^\d+(?:\.\d+)*\s*\S+", text or ""))


def _normalize_label(label: str) -> str:
    label = " ".join((label or "").split()).strip(" ：:")
    return re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", label)


def extract_inline_fields(text: str) -> list[dict]:
    """Extract non-empty ``label: value`` pairs from one block of text."""
    text = text or ""
    if "：" not in text and ":" not in text:
        return []

    pattern = re.compile(
        r"(?<!\S)(?P<label>[一-鿿A-Za-z][一-鿿A-Za-z0-9（）()、/\-\s]{0,27}?)\s*[：:]"
    )
    matches = list(pattern.finditer(text))
    fields: list[dict] = []
    seen: set[str] = set()
    for index, match in enumerate(matches):
        label = _normalize_label(match.group("label"))
        value_start = match.end()
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[value_start:value_end].strip()
        if not label or not value or len(label) > 28:
            continue
        if not re.search(r"[一-鿿A-Za-z]", label):
            continue
        key = label.replace(" ", "")
        if key in seen:
            continue
        seen.add(key)
        fields.append({"label": label, "value": value, "start": value_start, "end": value_end})
    return fields


def _paragraph_has_page_break(paragraph: Paragraph) -> bool:
    for node in paragraph._p.iter():
        if node.tag.endswith("}lastRenderedPageBreak"):
            return True
        if node.tag.endswith("}br") and node.get(qn("w:type")) == "page":
            return True
    return False


def _image_rel_ids(element) -> list[str]:
    rel_ids: list[str] = []
    for node in element.iter():
        if not node.tag.endswith("}blip"):
            continue
        rel_id = node.get(qn("r:embed"))
        if rel_id and rel_id not in rel_ids:
            rel_ids.append(rel_id)
    return rel_ids


def _image_meta(document: Document, rel_id: str) -> tuple[str, str]:
    part = document.part.related_parts.get(rel_id)
    if part is None:
        return "", ""
    blob = getattr(part, "blob", b"")
    return getattr(part, "content_type", "") or "", hashlib.sha1(blob).hexdigest()[:12]


def _image_block(
    document: Document,
    rel_id: str,
    image_index: int,
    order_index: int,
    page_index: int,
    section_title: str,
    previous_paragraph: str,
    *,
    table_index: int | None = None,
    row_index: int | None = None,
    col_index: int | None = None,
    left_label: str = "",
    top_label: str = "",
) -> DocumentBlock | None:
    content_type, image_hash = _image_meta(document, rel_id)
    if not image_hash:
        return None
    context = {
        "current_section": section_title,
        "previous_paragraph": previous_paragraph,
        "left_label": left_label,
        "top_label": top_label,
    }
    data = {
        "order_index": order_index,
        "page_index": page_index,
        "block_id": f"img_{image_index:03d}",
        "block_type": BlockType.image,
        "text": "",
        "section_title": section_title,
        "context": context,
        "image_rel_id": rel_id,
        "image_content_type": content_type,
        "image_hash": image_hash,
    }
    if table_index is not None:
        data.update(table_index=table_index, row_index=row_index, col_index=col_index)
    return _make_block(data)


def parse_docx(file_bytes: bytes, filename: str = "template.docx") -> ParsedDocument:
    """Parse DOCX bytes without writing the source file to disk."""
    document = Document(io.BytesIO(file_bytes))
    blocks: list[DocumentBlock] = []
    paragraph_index = 0
    table_index = 0
    image_index = 0
    order_index = 0
    page_index = 1
    section_title = ""
    previous_paragraph = ""

    for item in _iter_block_items(document):
        if isinstance(item, Paragraph):
            text = item.text.strip()
            if text:
                paragraph_index += 1
                order_index += 1
                if is_heading_text(text):
                    section_title = text
                data = {
                    "order_index": order_index,
                    "page_index": page_index,
                    "block_id": f"p_{paragraph_index:03d}",
                    "block_type": BlockType.paragraph,
                    "text": text,
                    "section_title": section_title,
                    "context": {
                        "current_section": section_title,
                        "previous_paragraph": previous_paragraph,
                    },
                    "inline_fields": [InlineField.model_validate(item) for item in extract_inline_fields(text)],
                }
                blocks.append(_make_block(data))
                previous_paragraph = text

            for rel_id in _image_rel_ids(item._p):
                image_index += 1
                order_index += 1
                block = _image_block(
                    document,
                    rel_id,
                    image_index,
                    order_index,
                    page_index,
                    section_title,
                    previous_paragraph,
                )
                if block:
                    blocks.append(block)
            if _paragraph_has_page_break(item):
                page_index += 1
            continue

        table_index += 1
        matrix = [[cell.text.strip() for cell in row.cells] for row in item.rows]
        for row_index, row in enumerate(item.rows, start=1):
            for col_index, cell in enumerate(row.cells, start=1):
                text = cell.text.strip()
                left_label = matrix[row_index - 1][col_index - 2] if col_index > 1 else ""
                top_label = matrix[row_index - 2][col_index - 1] if row_index > 1 else ""
                if text:
                    order_index += 1
                    data = {
                        "order_index": order_index,
                        "page_index": page_index,
                        "block_id": f"t_{table_index:03d}_r{row_index}_c{col_index}",
                        "block_type": BlockType.table_cell,
                        "text": text,
                        "section_title": section_title,
                        "table_index": table_index,
                        "row_index": row_index,
                        "col_index": col_index,
                        "context": {
                            "current_section": section_title,
                            "previous_paragraph": previous_paragraph,
                            "left_label": left_label,
                            "top_label": top_label,
                        },
                        "inline_fields": [InlineField.model_validate(item) for item in extract_inline_fields(text)],
                    }
                    blocks.append(_make_block(data))

                for rel_id in _image_rel_ids(cell._tc):
                    image_index += 1
                    order_index += 1
                    block = _image_block(
                        document,
                        rel_id,
                        image_index,
                        order_index,
                        page_index,
                        section_title,
                        previous_paragraph,
                        table_index=table_index,
                        row_index=row_index,
                        col_index=col_index,
                        left_label=left_label,
                        top_label=top_label,
                    )
                    if block:
                        blocks.append(block)

    return ParsedDocument(file_name=filename, blocks=blocks)
