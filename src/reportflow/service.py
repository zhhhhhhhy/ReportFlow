from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .agent import AgentSuggestionResult, DocumentAgent
from .errors import FormValidationError, TemplateValidationError
from .validation import validate_annotations, validate_form_data

from .models import (
    FieldAnnotation,
    FieldSuggestion,
    GeneratedArtifact,
    ParsedDocument,
    TemplateRecord,
)
from .llm_refiner import OpenAICompatibleRefiner
from .parser import parse_docx
from .renderer import convert_docx_to_pdf, fill_docx
from .suggestions import build_schema, build_suggestions


class TemplateNotFound(KeyError):
    pass


class TemplateService:
    """Small local repository plus the document processing use cases."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        refiner: OpenAICompatibleRefiner | None = None,
        document_agent: DocumentAgent | None = None,
    ):
        self.data_dir = Path(data_dir or os.getenv("REPORTFLOW_DATA_DIR", ".reportflow-data"))
        self.templates_dir = self.data_dir / "templates"
        self.templates_dir.mkdir(parents=True, exist_ok=True)
        self.refiner = refiner
        self.document_agent = document_agent or DocumentAgent(refiner=refiner)
        try:
            configured_limit = int(os.getenv("REPORTFLOW_MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))
        except ValueError:
            configured_limit = 50 * 1024 * 1024
        self.max_upload_bytes = max(1, configured_limit)

    def _template_dir(self, template_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", template_id or ""):
            raise TemplateNotFound(template_id)
        return self.templates_dir / template_id

    def _metadata_path(self, template_id: str) -> Path:
        return self._template_dir(template_id) / "metadata.json"

    def _read(self, template_id: str) -> TemplateRecord:
        path = self._metadata_path(template_id)
        if not path.exists():
            raise TemplateNotFound(template_id)
        try:
            return TemplateRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise TemplateValidationError("模板元数据损坏") from exc

    def _write(self, record: TemplateRecord) -> None:
        metadata = self._metadata_path(record.template_id)
        temporary = metadata.with_name(f".{metadata.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(record.model_dump_json(indent=2), encoding="utf-8")
            temporary.replace(metadata)
        finally:
            temporary.unlink(missing_ok=True)

    def create_template(self, file_bytes: bytes, filename: str) -> TemplateRecord:
        if not filename.lower().endswith(".docx"):
            raise TemplateValidationError("仅支持 .docx 模板")
        if len(file_bytes) > self.max_upload_bytes:
            raise TemplateValidationError(f"模板大小不能超过 {self.max_upload_bytes} 字节")
        if not file_bytes.startswith(b"PK"):
            raise TemplateValidationError("上传文件不是有效的 DOCX 压缩包")
        try:
            parsed: ParsedDocument = parse_docx(file_bytes, filename)
        except Exception as exc:  # noqa: BLE001
            raise TemplateValidationError("DOCX 模板解析失败") from exc
        template_id = uuid4().hex[:12]
        directory = self._template_dir(template_id)
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "original.docx").write_bytes(file_bytes)
        record = TemplateRecord(
            template_id=template_id,
            name=Path(filename).stem,
            original_filename=filename,
            blocks=parsed.blocks,
            created_at=datetime.now(timezone.utc),
            source_sha256=hashlib.sha256(file_bytes).hexdigest(),
            source_size_bytes=len(file_bytes),
        )
        self._write(record)
        return record

    def get_template(self, template_id: str) -> TemplateRecord:
        return self._read(template_id)

    def suggest_fields(self, template_id: str) -> list[FieldSuggestion]:
        record = self._read(template_id)
        return build_suggestions(record.blocks, record.annotations)

    async def suggest_fields_with_source(self, template_id: str) -> tuple[list[FieldSuggestion], str]:
        """Compatibility view over the bounded document-agent result."""
        result = await self.suggest_fields_with_agent(template_id)
        return result.suggestions, result.suggestion_source

    async def suggest_fields_with_agent(
        self,
        template_id: str,
    ) -> AgentSuggestionResult:
        record = self._read(template_id)
        return await self.document_agent.run(
            record.blocks,
            record.annotations,
            template_version_id=record.template_id,
        )

    def _validate_annotations(
        self,
        record: TemplateRecord,
        annotations: list[FieldAnnotation],
    ) -> list[FieldAnnotation]:
        return validate_annotations(record.blocks, annotations)

    def save_annotations(self, template_id: str, annotations: list[FieldAnnotation]) -> TemplateRecord:
        record = self._read(template_id)
        normalized = self._validate_annotations(record, annotations)
        record.annotations = normalized
        record.form_schema = build_schema(normalized, record.name)
        self._write(record)
        return record

    def _validated_form_data(self, record: TemplateRecord, form_data: dict) -> dict:
        return validate_form_data(record.form_schema, form_data)

    def generate(self, template_id: str, form_data: dict, convert_pdf: bool = False) -> GeneratedArtifact:
        record = self._read(template_id)
        validated_form_data = self._validated_form_data(record, form_data)
        original = self._template_dir(template_id) / "original.docx"
        filled, summary = fill_docx(
            original.read_bytes(),
            record.blocks,
            record.annotations,
            validated_form_data,
        )
        extension = "pdf" if convert_pdf else "docx"
        content_type = "application/pdf" if convert_pdf else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        content = convert_docx_to_pdf(filled) if convert_pdf else filled
        output_dir = self._template_dir(template_id) / "generated"
        output_dir.mkdir(exist_ok=True)
        output_name = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}.{extension}"
        (output_dir / output_name).write_bytes(content)
        return GeneratedArtifact(filename=output_name, content_type=content_type, content=content, summary=summary)
