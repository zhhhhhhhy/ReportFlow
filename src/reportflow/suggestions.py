from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from typing import Iterable

from .parser import extract_inline_fields
from .models import (
    DocumentBlock,
    FieldAnnotation,
    FieldSuggestion,
    FieldType,
    FormSchema,
    FormSchemaField,
    ReplaceMode,
    SuggestionTarget,
)


FIELD_KEY_MAP = {
    "公司名称": "company_name",
    "企业名称": "company_name",
    "委托单位": "company_name",
    "产品名称": "product_name",
    "项目名称": "project_name",
    "样品名称": "sample_name",
    "样品编号": "sample_no",
    "报告名称": "report_name",
    "报告编号": "report_no",
    "报告日期": "report_date",
    "检测日期": "test_date",
    "检验日期": "inspection_date",
    "联系人": "contact_name",
    "联系电话": "contact_phone",
    "电话": "contact_phone",
    "地址": "address",
    "邮箱": "email",
    "统一社会信用代码": "credit_code",
    "规格型号": "model",
    "型号": "model",
    "数量": "quantity",
    "金额": "amount",
    "价格": "price",
    "日期": "date",
    "商标": "brand",
}

FIELD_HINTS = (
    "公司", "企业", "单位", "委托", "产品", "项目", "样品", "报告", "检测", "检验",
    "型号", "规格", "数量", "日期", "时间", "地点", "地址", "电话", "邮箱", "联系人",
    "结论", "结果", "状态", "照片", "图片", "品牌", "编号",
)


def normalize_label(label: str) -> str:
    label = " ".join((label or "").strip().split())
    label = re.sub(r"^[（(]?\d+(?:\.\d+)*[）)]?[、.．\s-]*", "", label)
    return label.strip(" ：:，,。.;；、\t")


def make_field_key(label: str, field_type: FieldType = FieldType.text) -> str:
    normalized = normalize_label(label)
    compact = normalized.replace(" ", "")
    for known_label, field_key in FIELD_KEY_MAP.items():
        if known_label in compact:
            return f"image_{field_key}" if field_type == FieldType.image else field_key
    ascii_key = re.sub(r"[^a-zA-Z0-9]+", "_", normalized).strip("_").lower()
    if ascii_key:
        return ascii_key[:40] if re.match(r"^[a-z_]", ascii_key) else f"field_{ascii_key[:34]}"
    suffix = hashlib.sha1(compact.encode("utf-8")).hexdigest()[:8]
    return f"{'image' if field_type == FieldType.image else 'field'}_{suffix}"


def infer_field_type(label: str, block: DocumentBlock) -> FieldType:
    if block.block_type.value == "image":
        return FieldType.image
    if any(token in label for token in ("日期", "时间")):
        return FieldType.date
    if any(token in label for token in ("数量", "金额", "价格", "比例", "面积", "重量")):
        return FieldType.number
    if len(block.text) > 120:
        return FieldType.textarea
    return FieldType.text


def _is_valid_label(label: str) -> bool:
    label = normalize_label(label)
    if not label or len(label) > 28 or len(label) <= 1:
        return False
    if any(mark in label for mark in "。；;！？!?"):
        return False
    return bool(re.search(r"[一-鿿A-Za-z]", label)) and any(hint in label for hint in FIELD_HINTS)


def _standalone_label(block: DocumentBlock) -> str:
    text = normalize_label(block.text)
    match = re.match(r"^([^：:]{1,28})\s*[：:]\s*$", text)
    if match and _is_valid_label(match.group(1)):
        return normalize_label(match.group(1))
    if block.block_type.value == "image":
        context = block.context
        for key in ("left_label", "top_label", "previous_paragraph"):
            candidate = normalize_label(str(context.get(key, "")))
            inline = extract_inline_fields(candidate)
            if inline:
                candidate = normalize_label(inline[0]["label"])
            elif "：" in candidate or ":" in candidate:
                candidate = normalize_label(re.split(r"[：:]", candidate, maxsplit=1)[0])
            if _is_valid_label(candidate):
                return candidate
    return ""


def _suggestion_id(field_key: str, targets: list[SuggestionTarget]) -> str:
    raw = field_key + "|" + "|".join(target.block_uid for target in targets)
    return "sug_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def build_suggestions(
    blocks: Iterable[DocumentBlock],
    existing_annotations: Iterable[FieldAnnotation] = (),
) -> list[FieldSuggestion]:
    """Build deterministic rule suggestions; the caller may ask an LLM to refine them."""
    existing = {item.block_uid or item.block_id for item in existing_annotations}
    grouped: OrderedDict[tuple[str, str], FieldSuggestion] = OrderedDict()

    for block in blocks:
        inline = block.inline_fields
        candidates = [(item.label, ReplaceMode.after_label, 0.96, "检测到显式的“标签：值”结构") for item in inline]
        if not candidates:
            label = _standalone_label(block)
            if label:
                candidates = [(label, ReplaceMode.after_label, 0.78, "根据字段关键词识别到可填写标签")]
        if block.block_uid in existing or block.block_id in existing:
            continue

        for label, replace_mode, confidence, reason in candidates:
            label = normalize_label(label)
            if not _is_valid_label(label):
                continue
            field_type = infer_field_type(label, block)
            field_key = make_field_key(label, field_type)
            target = SuggestionTarget(block_id=block.block_id, block_uid=block.block_uid, text=block.text)
            group_key = (field_key, label)
            suggestion = grouped.get(group_key)
            if suggestion is None:
                suggestion = FieldSuggestion(
                    suggestion_id="pending",
                    field_key=field_key,
                    field_label=label,
                    field_type=field_type,
                    replace_mode=replace_mode,
                    confidence=confidence,
                    reason=reason,
                    targets=[target],
                )
                grouped[group_key] = suggestion
            elif target.block_uid not in {item.block_uid for item in suggestion.targets}:
                suggestion.targets.append(target)
                suggestion.confidence = max(suggestion.confidence, confidence)

    result = list(grouped.values())
    for suggestion in result:
        suggestion.suggestion_id = _suggestion_id(suggestion.field_key, suggestion.targets)
    return result


def build_schema(annotations: Iterable[FieldAnnotation], template_name: str = "") -> FormSchema:
    fields: list[FormSchemaField] = []
    seen: set[str] = set()
    for annotation in annotations:
        if annotation.field_key in seen:
            continue
        seen.add(annotation.field_key)
        fields.append(
            FormSchemaField(
                field_key=annotation.field_key,
                field_label=annotation.field_label,
                field_type=annotation.field_type,
                required=annotation.required,
                replace_mode=annotation.replace_mode,
                default_value=annotation.default_value,
                options=annotation.options,
                description=annotation.description,
                source_block_id=annotation.block_id,
                source_block_uid=annotation.block_uid,
            )
        )
    return FormSchema(template_name=template_name, fields=fields)
