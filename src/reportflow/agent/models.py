from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..models import BlockType, FieldSuggestion, FieldType, ReplaceMode


class AgentReviewStatus(str, Enum):
    ready_for_review = "ready_for_review"
    needs_review = "needs_review"
    rejected = "rejected"


class AgentSuggestionSource(str, Enum):
    rules = "rules"
    rules_llm = "rules+llm"
    agent = "agent"


class AgentIssueSeverity(str, Enum):
    review = "review"
    error = "error"


class AgentIssueCode(str, Enum):
    candidate_budget_exceeded = "candidate_budget_exceeded"
    snapshot_mismatch = "snapshot_mismatch"
    duplicate_snapshot_anchor = "duplicate_snapshot_anchor"
    target_not_found = "target_not_found"
    target_version_mismatch = "target_version_mismatch"
    target_not_in_evidence = "target_not_in_evidence"
    duplicate_target_field = "duplicate_target_field"
    multiple_fields_same_block = "multiple_fields_same_block"
    inconsistent_field_metadata = "inconsistent_field_metadata"
    field_block_type_mismatch = "field_block_type_mismatch"
    multiple_inline_fields = "multiple_inline_fields"
    label_anchor_not_unique = "label_anchor_not_unique"
    non_default_replace_mode = "non_default_replace_mode"
    low_confidence = "low_confidence"
    agent_discovered_field = "agent_discovered_field"
    planner_unavailable = "planner_unavailable"
    planning_budget_exhausted = "planning_budget_exhausted"
    tool_budget_exhausted = "tool_budget_exhausted"
    tool_input_rejected = "tool_input_rejected"
    agent_addition_disabled = "agent_addition_disabled"
    agent_plan_rejected = "agent_plan_rejected"
    agent_run_timeout = "agent_run_timeout"


class AgentActionType(str, Enum):
    inspect_block = "inspect_block"
    search_blocks = "search_blocks"
    validate_anchor = "validate_anchor"
    finalize = "finalize"


class AgentPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_version: str = Field(default="agent-review-v3", min_length=1, max_length=64)
    max_steps: int = Field(default=8, ge=1, le=32)
    max_run_seconds: float = Field(default=60.0, ge=1.0, le=600.0)
    max_tool_calls: int = Field(default=6, ge=1, le=32)
    max_evidence_calls: int = Field(default=500, ge=1, le=500)
    max_candidates: int = Field(default=500, ge=1, le=500)
    max_agent_suggestions: int = Field(default=100, ge=1, le=500)
    max_search_results: int = Field(default=8, ge=1, le=25)
    context_window: int = Field(default=1, ge=0, le=5)
    max_evidence_text_bytes: int = Field(default=4096, ge=128, le=64 * 1024)
    minimum_clear_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    allow_agent_additions: bool = True
    require_review_for_agent_changes: bool = True


class AgentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: AgentActionType
    arguments: dict[str, Any] = Field(default_factory=dict)
    suggestions: list[FieldSuggestion] = Field(default_factory=list, max_length=500)
    rationale: str = Field(default="", max_length=2000)


class BlockEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    block_id: str
    block_uid: str
    block_type: BlockType
    order_index: int
    page_index: int
    section_title: str = ""
    text: str = ""
    context: dict[str, str] = Field(default_factory=dict)
    is_target: bool = False


class AgentToolTrace(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence: int = Field(ge=1)
    tool_name: str
    arguments: dict[str, str | int | None] = Field(default_factory=dict)
    outcome: str
    result_count: int = Field(default=0, ge=0)


class AgentIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: AgentIssueCode
    severity: AgentIssueSeverity
    message: str
    candidate_id: str | None = None
    block_uid: str | None = None


class AgentReviewCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str
    suggestion_id: str
    source: AgentSuggestionSource
    field_key: str = Field(min_length=1, max_length=128)
    field_label: str = Field(min_length=1, max_length=128)
    field_type: FieldType
    required: bool = False
    replace_mode: ReplaceMode
    target_block_id: str
    target_block_uid: str
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = ""
    evidence: list[BlockEvidence] = Field(default_factory=list)
    requires_review: bool = False


class AgentReviewPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str
    template_version_id: str = Field(min_length=1, max_length=128)
    document_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_version: str
    status: AgentReviewStatus
    candidates: list[AgentReviewCandidate] = Field(default_factory=list)
    issues: list[AgentIssue] = Field(default_factory=list)
    tool_trace: list[AgentToolTrace] = Field(default_factory=list)
    strategy: str = Field(default="rules_with_verifier", max_length=64)
    fallback_used: bool = False
    rule_candidate_count: int = Field(default=0, ge=0)
    final_suggestion_count: int = Field(default=0, ge=0)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class AgentSuggestionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suggestions: list[FieldSuggestion] = Field(default_factory=list)
    suggestion_source: str
    run: AgentReviewPlan
