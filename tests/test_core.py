from __future__ import annotations

import io

import pytest

from docx import Document

from reportflow.errors import public_form_validation_issues
from reportflow.models import FieldAnnotation, FormSchema, ReplaceMode
from reportflow.parser import parse_docx
from reportflow.isolated_parser import parse_docx_isolated
from reportflow.service import FormValidationError, TemplateService, TemplateValidationError
from reportflow.suggestions import build_schema, build_suggestions
from reportflow.validation import validate_form_data
from reportflow.renderer import fill_docx


def make_template() -> bytes:
    document = Document()
    document.add_heading("1 检测报告", level=1)
    document.add_paragraph("公司名称：旧公司 联系人：旧联系人")
    document.add_paragraph("报告日期：2026-01-01")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "项目名称"
    table.cell(0, 1).text = "项目名称：旧项目"
    table.cell(1, 0).text = "数量"
    table.cell(1, 1).text = "数量：1"
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def test_parser_emits_ordered_blocks_and_inline_fields():
    parsed = parse_docx(make_template(), "demo.docx")

    assert parsed.file_name == "demo.docx"
    assert [block.block_id for block in parsed.blocks[:3]] == ["p_001", "p_002", "p_003"]
    assert parsed.blocks[1].inline_fields[0].label == "公司名称"
    table_blocks = [block for block in parsed.blocks if block.block_type.value == "table_cell"]
    assert table_blocks[0].block_id == "t_001_r1_c1"
    assert table_blocks[1].inline_fields[0].label == "项目名称"
    assert all(block.block_uid.startswith("blk_") for block in parsed.blocks)


def test_isolated_parser_preserves_document_contract():
    parsed = parse_docx_isolated(
        make_template(),
        "demo.docx",
        max_upload_bytes=50 * 1024 * 1024,
        max_docx_members=2000,
        max_docx_uncompressed_bytes=250 * 1024 * 1024,
        max_docx_compression_ratio=1000.0,
        memory_limit_bytes=512 * 1024 * 1024,
        timeout_seconds=30.0,
    )
    assert parsed.file_name == "demo.docx"
    assert parsed.blocks[0].block_id == "p_001"


def test_rules_create_grouped_suggestions_and_schema():
    parsed = parse_docx(make_template())
    suggestions = build_suggestions(parsed.blocks)
    keys = {item.field_key for item in suggestions}

    assert {"company_name", "contact_name", "report_date", "project_name", "quantity"} <= keys
    date = next(item for item in suggestions if item.field_key == "report_date")
    assert date.field_type.value == "date"
    schema = build_schema(
        [
            FieldAnnotation(
                block_id=date.targets[0].block_id,
                block_uid=date.targets[0].block_uid,
                field_key=date.field_key,
                field_label=date.field_label,
            )
        ],
        "demo",
    )
    assert schema.fields[0].field_key == "report_date"


def test_renderer_replaces_paragraph_and_table_in_standalone_project():
    parsed = parse_docx(make_template())
    company = next(item for item in parsed.blocks if item.block_id == "p_002")
    project = next(item for item in parsed.blocks if item.block_id == "t_001_r1_c2")
    annotations = [
        FieldAnnotation(
            block_id=company.block_id,
            block_uid=company.block_uid,
            field_key="company_name",
            field_label="公司名称",
            replace_mode=ReplaceMode.after_label,
        ),
        FieldAnnotation(
            block_id=project.block_id,
            block_uid=project.block_uid,
            field_key="project_name",
            field_label="项目名称",
            replace_mode=ReplaceMode.after_label,
        ),
    ]
    filled, summary = fill_docx(
        make_template(),
        parsed.blocks,
        annotations,
        {"company_name": "新公司", "project_name": "新项目"},
    )

    output = Document(io.BytesIO(filled))
    assert "公司名称：新公司" in output.paragraphs[1].text
    assert output.tables[0].cell(0, 1).text == "项目名称：新项目"
    assert summary.filled_count == 2
    assert summary.skipped_count == 0


def test_service_is_local_and_persistent(tmp_path):
    service = TemplateService(tmp_path)
    record = service.create_template(make_template(), "demo.docx")
    assert service.get_template(record.template_id).name == "demo"
    assert service.suggest_fields(record.template_id)

    block = next(item for item in record.blocks if item.block_id == "p_002")
    service.save_annotations(
        record.template_id,
        [
            FieldAnnotation(
                block_id=block.block_id,
                block_uid=block.block_uid,
                field_key="company_name",
                field_label="公司名称",
            )
        ],
    )
    artifact = service.generate(record.template_id, {"company_name": "本地生成公司"})
    assert artifact.content_type.startswith("application/vnd.openxmlformats")
    assert artifact.summary.filled_count == 1
    assert (tmp_path / "templates" / record.template_id / "original.docx").exists()



def test_suggestion_source_reflects_actual_llm_acceptance(tmp_path):
    import asyncio

    class StubRefiner:
        def __init__(self):
            self.accepted = False

        async def refine_with_outcome(self, suggestions):
            return suggestions, self.accepted

    refiner = StubRefiner()
    service = TemplateService(tmp_path, refiner=refiner)
    record = service.create_template(make_template(), "demo.docx")

    fallback, source = asyncio.run(
        service.suggest_fields_with_source(record.template_id)
    )
    assert fallback
    assert source == "rules"

    refiner.accepted = True
    refined, source = asyncio.run(
        service.suggest_fields_with_source(record.template_id)
    )
    assert refined == fallback
    assert source == "rules+llm"

def test_service_fails_closed_on_invalid_targets_and_form_values(tmp_path):
    service = TemplateService(tmp_path)
    record = service.create_template(make_template(), "demo.docx")
    block = next(item for item in record.blocks if item.block_id == "p_002")

    with pytest.raises(TemplateValidationError):
        service.save_annotations(
            record.template_id,
            [
                FieldAnnotation(
                    block_id="../outside",
                    field_key="company_name",
                    field_label="公司名称",
                )
            ],
        )

    service.save_annotations(
        record.template_id,
        [
            FieldAnnotation(
                block_id=block.block_id,
                block_uid=block.block_uid,
                field_key="company_name",
                field_label="公司名称",
                required=True,
            )
        ],
    )
    with pytest.raises(FormValidationError) as error:
        service.generate(record.template_id, {})
    assert error.value.issues[0]["code"] == "required"


def test_form_validation_rejects_oversized_and_nested_values():
    schema = FormSchema.model_validate({"fields": [{"field_key": "name", "field_label": "名称", "field_type": "text"}]})
    with pytest.raises(FormValidationError) as oversized:
        validate_form_data(schema, {"name": "x" * 20}, max_value_bytes=10)
    assert oversized.value.issues[0]["code"] == "value_too_large"

    with pytest.raises(FormValidationError) as nested:
        validate_form_data(schema, {"name": {"nested": "value"}})
    assert nested.value.issues[0]["code"] == "invalid_value_type"


def test_form_validation_does_not_reflect_unknown_or_oversized_field_keys():
    schema = FormSchema.model_validate(
        {
            "fields": [
                {
                    "field_key": "name",
                    "field_label": "名称",
                    "field_type": "text",
                }
            ]
        }
    )
    opaque_key = "user-supplied-opaque-key"
    oversized_key = "x" * 4096
    with pytest.raises(FormValidationError) as error:
        validate_form_data(
            schema,
            {
                "name": "合法值",
                opaque_key: {"nested": "private-value"},
                oversized_key: "private-value",
            },
        )

    assert error.value.issues == [
        {
            "field_key": "*",
            "code": "field_key_too_long",
            "message": "字段名过长",
        },
        {
            "field_key": "*",
            "code": "unknown_field",
            "message": "包含当前 Schema 未定义的字段",
        },
    ]
    assert opaque_key not in str(error.value.issues)
    assert oversized_key not in str(error.value.issues)
    assert "private-value" not in str(error.value.issues)


def test_public_form_issues_allow_only_schema_keys_codes_and_fixed_messages():
    opaque_key = "user-supplied-opaque-key"
    private_text = "private-diagnostic-text"
    issues = public_form_validation_issues(
        [
            {
                "field_key": "name",
                "code": "invalid_number",
                "message": private_text,
            },
            {
                "field_key": opaque_key,
                "code": "internal_failure",
                "message": private_text,
            },
            {
                "field_key": opaque_key,
                "code": "internal_failure",
                "message": private_text,
            },
        ],
        allowed_field_keys={"name"},
    )

    assert issues == [
        {
            "field_key": "name",
            "code": "invalid_number",
            "message": "字段必须是数字",
        },
        {
            "field_key": "*",
            "code": "invalid_value",
            "message": "字段值无效",
        },
    ]
    assert opaque_key not in str(issues)
    assert private_text not in str(issues)


def test_isolated_parser_applies_memory_limit(monkeypatch):
    import resource

    from reportflow.isolated_parser import _apply_resource_limits

    calls = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))
    _apply_resource_limits(2.1, 128 * 1024 * 1024)
    assert (resource.RLIMIT_CPU, (4, 5)) in calls
    if hasattr(resource, "RLIMIT_AS"):
        assert (resource.RLIMIT_AS, (128 * 1024 * 1024, 128 * 1024 * 1024)) in calls
    with pytest.raises(ValueError, match="memory limit"):
        _apply_resource_limits(2.0, 0)

    def denied(*_args):
        raise OSError("denied")

    monkeypatch.setattr(resource, "setrlimit", denied)
    with pytest.raises(OSError, match="denied"):
        _apply_resource_limits(2.0, 128 * 1024 * 1024)
