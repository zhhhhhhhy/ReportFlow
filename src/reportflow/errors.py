from __future__ import annotations


PUBLIC_FORM_VALIDATION_MESSAGE = "表单数据校验失败"
PUBLIC_FORM_ISSUE_MESSAGES = {
    "too_many_fields": "字段数量超过限制",
    "field_key_too_long": "字段名过长",
    "invalid_image_asset_ref": "图片字段必须是有效的 asset_id 引用",
    "invalid_value_type": "字段值必须是标量",
    "value_too_large": "字段值过大",
    "unknown_field": "包含当前 Schema 未定义的字段",
    "required": "字段必填",
    "invalid_option": "字段值不在 options 中",
    "invalid_number": "字段必须是数字",
    "invalid_date": "字段必须是 YYYY-MM-DD 日期",
    "invalid_value": "字段值无效",
}
MAX_PUBLIC_FORM_ISSUES = 502


def public_form_validation_issues(
    issues: list[dict[str, str]],
    *,
    allowed_field_keys: set[str],
) -> list[dict[str, str]]:
    """Return bounded, deduplicated issues without reflecting unknown input."""
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for issue in issues[:MAX_PUBLIC_FORM_ISSUES]:
        raw_code = issue.get("code") if isinstance(issue, dict) else None
        code = (
            raw_code
            if raw_code in PUBLIC_FORM_ISSUE_MESSAGES
            else "invalid_value"
        )
        raw_field_key = (
            issue.get("field_key") if isinstance(issue, dict) else None
        )
        field_key = (
            raw_field_key
            if isinstance(raw_field_key, str)
            and raw_field_key in allowed_field_keys
            else "*"
        )
        identity = (field_key, code)
        if identity in seen:
            continue
        seen.add(identity)
        normalized.append(
            {
                "field_key": field_key,
                "code": code,
                "message": PUBLIC_FORM_ISSUE_MESSAGES[code],
            }
        )
    return normalized


class TemplateValidationError(ValueError):
    """A client supplied an invalid template or annotation payload."""


class ArtifactValidationError(ValueError):
    """The generated artifact is unsafe, malformed, or exceeds its limit."""


class DocumentRenderTimeout(ArtifactValidationError):
    """The isolated document renderer exceeded its hard deadline."""


class FormValidationError(ValueError):
    """The submitted form data does not satisfy the saved form schema."""

    def __init__(self, issues: list[dict[str, str]]):
        self.issues = issues
        super().__init__(PUBLIC_FORM_VALIDATION_MESSAGE)
