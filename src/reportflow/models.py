from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class BlockType(str, Enum):
    paragraph = "paragraph"
    table_cell = "table_cell"
    image = "image"


class FieldType(str, Enum):
    text = "text"
    textarea = "textarea"
    number = "number"
    date = "date"
    select = "select"
    image = "image"


class ReplaceMode(str, Enum):
    whole_block = "whole_block"
    after_label = "after_label"
    append = "append"


class InlineField(BaseModel):
    label: str
    value: str = ""
    start: int = 0
    end: int = 0


class DocumentBlock(BaseModel):
    order_index: int
    page_index: int = 1
    block_id: str
    block_uid: str
    block_type: BlockType
    text: str = ""
    section_title: str = ""
    context: dict[str, Any] = Field(default_factory=dict)
    inline_fields: list[InlineField] = Field(default_factory=list)
    table_index: int | None = None
    row_index: int | None = None
    col_index: int | None = None
    image_rel_id: str | None = None
    image_content_type: str | None = None
    image_hash: str | None = None


class ParsedDocument(BaseModel):
    file_name: str
    blocks: list[DocumentBlock] = Field(default_factory=list)


class SuggestionTarget(BaseModel):
    block_id: str
    block_uid: str
    text: str = ""


class FieldSuggestion(BaseModel):
    suggestion_id: str
    field_key: str = Field(min_length=1, max_length=128)
    field_label: str = Field(min_length=1, max_length=128)
    field_type: FieldType = FieldType.text
    required: bool = False
    replace_mode: ReplaceMode = ReplaceMode.after_label
    targets: list[SuggestionTarget] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""
    source: str = Field(default="rules", min_length=1, max_length=64)
    evidence_block_uids: list[str] = Field(default_factory=list, max_length=100)
    requires_review: bool = False
    review_reasons: list[str] = Field(default_factory=list, max_length=20)


class FieldAnnotation(BaseModel):
    block_id: str
    field_key: str = Field(min_length=1, max_length=128)
    field_label: str = Field(min_length=1, max_length=128)
    block_uid: str | None = None
    field_type: FieldType = FieldType.text
    required: bool = False
    replace_mode: ReplaceMode = ReplaceMode.after_label
    default_value: str = ""
    options: list[str] = Field(default_factory=list)
    description: str = ""


class ImageAssetRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1, max_length=128)


class AnnotationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    annotations: list[FieldAnnotation] = Field(default_factory=list, max_length=500)


class FormSchemaField(BaseModel):
    field_key: str
    field_label: str
    field_type: FieldType
    required: bool = False
    replace_mode: ReplaceMode = ReplaceMode.after_label
    default_value: str = ""
    options: list[str] = Field(default_factory=list)
    description: str = ""
    source_block_id: str = ""
    source_block_uid: str | None = None


class FormSchema(BaseModel):
    template_name: str = ""
    fields: list[FormSchemaField] = Field(default_factory=list)


class TemplateRecord(BaseModel):
    template_id: str
    name: str
    original_filename: str
    blocks: list[DocumentBlock] = Field(default_factory=list)
    annotations: list[FieldAnnotation] = Field(default_factory=list)
    form_schema: FormSchema = Field(default_factory=FormSchema)
    created_at: datetime
    source_sha256: str = ""
    source_size_bytes: int = 0


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    form_data: dict[str, Any] = Field(default_factory=dict)
    convert_pdf: bool = False


class FillSummary(BaseModel):
    filled_count: int = 0
    skipped_count: int = 0
    details: list[dict[str, Any]] = Field(default_factory=list)


class GeneratedArtifact(BaseModel):
    filename: str
    content_type: str
    content: bytes
    summary: FillSummary
