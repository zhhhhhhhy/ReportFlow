from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .agent import AgentSuggestionResult, DocumentAgent
from .config import Settings
from .errors import TemplateValidationError
from .llm_refiner import OpenAICompatibleRefiner
from .metrics import TEMPLATE_PARSE_OUTCOMES, TEMPLATE_PARSE_SECONDS
from .models import (
    FieldAnnotation,
    FieldSuggestion,
    FormSchema,
    ParsedDocument,
    TemplateRecord,
)
from .isolated_parser import parse_docx_isolated
from .repositories import AuditContext
from .runtime import ProductionRuntime
from .suggestions import build_schema
from .validation import validate_annotations

class ProductionTemplateService:
    def __init__(self, runtime: ProductionRuntime):
        self.runtime = runtime

    @property
    def settings(self) -> Settings:
        return self.runtime.settings

    @staticmethod
    def normalize_filename(filename: str) -> str:
        raw = filename or ""
        if "\r" in raw or "\n" in raw:
            raise TemplateValidationError("模板文件名无效")
        normalized = Path(raw.replace("\\", "/")).name.strip()
        if not normalized or len(normalized) > 255:
            raise TemplateValidationError("模板文件名无效")
        return normalized

    def parse_upload(self, content: bytes, filename: str) -> ParsedDocument:
        started = time.perf_counter()
        outcome = "failed"
        try:
            filename = self.normalize_filename(filename)
            parsed = parse_docx_isolated(
                content,
                filename,
                max_upload_bytes=self.settings.max_upload_bytes,
                max_docx_members=self.settings.max_docx_members,
                max_docx_uncompressed_bytes=self.settings.max_docx_uncompressed_bytes,
                max_docx_compression_ratio=self.settings.max_docx_compression_ratio,
                memory_limit_bytes=self.settings.docx_parse_memory_bytes,
                timeout_seconds=self.settings.template_parse_timeout_seconds,
            )
        except TemplateValidationError:
            outcome = "rejected"
            raise
        else:
            outcome = "succeeded"
            return parsed
        finally:
            TEMPLATE_PARSE_OUTCOMES.labels(outcome).inc()
            TEMPLATE_PARSE_SECONDS.observe(time.perf_counter() - started)

    async def upload(
        self,
        tenant_id: str,
        content: bytes,
        filename: str,
        request_id: str,
        template_id: str | None = None,
        actor_id: str | None = None,
    ):
        filename = self.normalize_filename(filename)
        parsed = await asyncio.to_thread(self.parse_upload, content, filename)
        upload_id = uuid4().hex
        object_key = f"tenants/{tenant_id}/templates/{upload_id}/original.docx"
        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        try:
            metadata = await asyncio.to_thread(
                self.runtime.object_store.put,
                object_key,
                content,
                content_type,
            )
            version = await self.runtime.templates.create_version(
                tenant_id=tenant_id,
                name=Path(filename).stem,
                original_filename=filename,
                template_id=template_id.strip() if template_id else None,
                original_object_key=object_key,
                original_sha256=metadata.sha256,
                original_size_bytes=metadata.size_bytes,
                parsed_document=parsed,
                annotations=[],
                form_schema=FormSchema(template_name=Path(filename).stem),
                audit=AuditContext(
                    request_id=request_id,
                    actor_id=actor_id,
                    action="template.upload",
                    resource_type="template_version",
                    outcome="success",
                ),
            )
        except Exception:
            try:
                await asyncio.to_thread(self.runtime.object_store.delete, object_key)
            except Exception:
                pass
            raise

        return version

    @staticmethod
    def as_record(version) -> TemplateRecord:
        parsed = ParsedDocument.model_validate(version.parsed_document)
        annotations = [
            FieldAnnotation.model_validate(item)
            for item in (version.annotations or [])
        ]
        schema = FormSchema.model_validate(version.form_schema or {})
        return TemplateRecord(
            template_id=version.id,
            name=schema.template_name or parsed.file_name,
            original_filename=version.original_filename,
            blocks=parsed.blocks,
            annotations=annotations,
            form_schema=schema,
            created_at=version.created_at or datetime.now(timezone.utc),
            source_sha256=version.original_sha256,
            source_size_bytes=version.original_size_bytes,
        )

    async def suggestions(
        self,
        tenant_id: str,
        version_id: str,
        refiner: OpenAICompatibleRefiner | None = None,
    ) -> tuple[list[FieldSuggestion], str]:
        result = await self.suggestions_with_agent(
            tenant_id,
            version_id,
            agent=DocumentAgent(refiner=refiner),
        )
        return result.suggestions, result.suggestion_source

    async def suggestions_with_agent(
        self,
        tenant_id: str,
        version_id: str,
        *,
        agent: DocumentAgent | None = None,
        refiner: OpenAICompatibleRefiner | None = None,
    ) -> AgentSuggestionResult:
        version = await self.runtime.templates.get_version(tenant_id, version_id)
        record = self.as_record(version)
        document_agent = agent or DocumentAgent(refiner=refiner)
        return await document_agent.run(
            record.blocks,
            record.annotations,
            template_version_id=version_id,
        )

    async def save_annotations(
        self,
        tenant_id: str,
        version_id: str,
        annotations: list[FieldAnnotation],
        request_id: str | None = None,
        actor_id: str | None = None,
    ):
        version = await self.runtime.templates.get_version(tenant_id, version_id)
        record = self.as_record(version)
        normalized = validate_annotations(record.blocks, annotations)
        schema = build_schema(normalized, record.name)
        return await self.runtime.templates.save_version_annotations(
            tenant_id=tenant_id,
            version_id=version_id,
            annotations=normalized,
            form_schema=schema,
            audit=(
                AuditContext(
                    request_id=request_id,
                    actor_id=actor_id,
                    action="template.annotations.updated",
                    resource_type="template_version",
                    outcome="success",
                )
                if request_id is not None
                else None
            ),
        )
