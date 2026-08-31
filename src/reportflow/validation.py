from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError
from typing import Any

from .errors import FormValidationError, TemplateValidationError
from .image_assets import SUPPORTED_IMAGE_CONTENT_TYPES
from .models import DocumentBlock, FieldAnnotation, FieldType, FormSchema, ImageAssetRef


def validate_annotations(
    blocks: list[DocumentBlock],
    annotations: list[FieldAnnotation],
) -> list[FieldAnnotation]:
    if len(annotations) > 500:
        raise TemplateValidationError("标注数量不能超过 500")
    blocks_by_id = {block.block_id: block for block in blocks}
    normalized: list[FieldAnnotation] = []
    seen_targets: set[tuple[str, str]] = set()
    for annotation in annotations:
        block = blocks_by_id.get(annotation.block_id)
        if block is None:
            raise TemplateValidationError(f"标注目标不存在: {annotation.block_id}")
        if annotation.block_uid and annotation.block_uid != block.block_uid:
            raise TemplateValidationError(f"标注目标版本不匹配: {annotation.block_id}")
        block_is_image = block.block_type.value == "image"
        annotation_is_image = annotation.field_type.value == FieldType.image.value
        if block_is_image != annotation_is_image:
            raise TemplateValidationError(
                f"图片 block 必须使用 image 字段，普通 block 不能使用 image 字段: {annotation.field_key}"
            )
        if annotation_is_image and annotation.default_value:
            raise TemplateValidationError("图片字段不能设置文本默认值")
        if annotation_is_image and block.image_content_type not in SUPPORTED_IMAGE_CONTENT_TYPES:
            raise TemplateValidationError("当前模板图片格式暂不支持替换")
        if annotation.field_type.value != "select" and annotation.options:
            raise TemplateValidationError(f"非 select 字段不能设置 options: {annotation.field_key}")
        target_key = (annotation.block_id, annotation.field_key)
        if target_key in seen_targets:
            raise TemplateValidationError(f"同一 block 不能重复标注字段: {annotation.field_key}")
        seen_targets.add(target_key)
        normalized.append(annotation.model_copy(update={"block_uid": block.block_uid}))
    return normalized


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def validate_form_data(
    schema: FormSchema,
    form_data: dict[str, Any],
    *,
    max_fields: int = 500,
    max_value_bytes: int = 100_000,
) -> dict[str, Any]:
    effective = dict(form_data)
    issues: list[dict[str, str]] = []
    if len(form_data) > max_fields:
        raise FormValidationError([
            {
                "field_key": "*",
                "code": "too_many_fields",
                "message": f"字段数量不能超过 {max_fields}",
            }
        ])
    fields_by_key = {field.field_key: field for field in schema.fields}
    unknown_fields_present = False
    oversized_field_key_present = False
    for key, value in form_data.items():
        key_text = str(key)
        if len(key_text) > 128:
            oversized_field_key_present = True
            continue
        field = fields_by_key.get(key_text)
        if field is None:
            unknown_fields_present = True
            continue
        if field.field_type == FieldType.image:
            try:
                effective[key_text] = ImageAssetRef.model_validate(value).model_dump(mode="json")
            except ValidationError:
                issues.append({"field_key": key_text, "code": "invalid_image_asset_ref", "message": "图片字段必须是有效的 asset_id 引用"})
            continue
        if isinstance(value, (dict, list, tuple, set)):
            issues.append({"field_key": key_text, "code": "invalid_value_type", "message": "字段值必须是标量"})
            continue
        if value is not None and len(str(value).encode("utf-8")) > max_value_bytes:
            issues.append({"field_key": key_text, "code": "value_too_large", "message": "字段值过大"})
    if oversized_field_key_present:
        issues.append(
            {
                "field_key": "*",
                "code": "field_key_too_long",
                "message": "字段名过长",
            }
        )
    if unknown_fields_present:
        issues.append(
            {
                "field_key": "*",
                "code": "unknown_field",
                "message": "包含当前 Schema 未定义的字段",
            }
        )
    for field in schema.fields:
        if field.field_key not in effective and field.default_value != "":
            effective[field.field_key] = field.default_value
        value = effective.get(field.field_key)
        if _is_blank(value):
            if field.required:
                issues.append({"field_key": field.field_key, "code": "required", "message": "字段必填"})
            continue
        if field.field_type == FieldType.image:
            try:
                ImageAssetRef.model_validate(value)
            except ValidationError:
                issues.append({"field_key": field.field_key, "code": "invalid_image_asset_ref", "message": "图片字段必须是有效的 asset_id 引用"})
        elif field.field_type.value == "select" and str(value) not in field.options:
            issues.append({"field_key": field.field_key, "code": "invalid_option", "message": "字段值不在 options 中"})
        elif field.field_type.value == "number":
            try:
                Decimal(str(value))
            except (InvalidOperation, ValueError):
                issues.append({"field_key": field.field_key, "code": "invalid_number", "message": "字段必须是数字"})
        elif field.field_type.value == "date":
            try:
                date.fromisoformat(str(value))
            except ValueError:
                issues.append({"field_key": field.field_key, "code": "invalid_date", "message": "字段必须是 YYYY-MM-DD 日期"})
    if issues:
        raise FormValidationError(issues)
    return effective


def image_asset_ids(schema: FormSchema, form_data: dict[str, Any]) -> list[str]:
    """Extract normalized image references after form validation."""
    asset_ids: set[str] = set()
    for field in schema.fields:
        if field.field_type != FieldType.image or field.field_key not in form_data:
            continue
        try:
            reference = ImageAssetRef.model_validate(form_data[field.field_key])
        except ValidationError as exc:
            raise FormValidationError([
                {"field_key": field.field_key, "code": "invalid_image_asset_ref", "message": "图片字段必须是有效的 asset_id 引用"}
            ]) from exc
        asset_ids.add(reference.asset_id)
    return sorted(asset_ids)
