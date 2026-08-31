from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict

from ..models import DocumentBlock, FieldType, ReplaceMode
from ..suggestions import normalize_label
from .models import (
    AgentIssue,
    AgentIssueCode,
    AgentIssueSeverity,
    AgentPolicy,
    AgentReviewCandidate,
    AgentReviewPlan,
    AgentReviewStatus,
    AgentSuggestionSource,
)


ISSUE_MESSAGES = {
    AgentIssueCode.candidate_budget_exceeded: "候选数量超过本次 Agent 预算",
    AgentIssueCode.snapshot_mismatch: "计划绑定的解析快照与当前模板版本不一致",
    AgentIssueCode.duplicate_snapshot_anchor: "解析快照包含重复 block 锚点",
    AgentIssueCode.target_not_found: "候选目标不在当前解析快照中",
    AgentIssueCode.target_version_mismatch: "候选 block_id 与 block_uid 不匹配",
    AgentIssueCode.target_not_in_evidence: "候选证据未包含目标 block",
    AgentIssueCode.duplicate_target_field: "同一 block 与字段组合被重复提出",
    AgentIssueCode.multiple_fields_same_block: "同一 block 被提出多个字段",
    AgentIssueCode.inconsistent_field_metadata: "同一字段在不同目标上的元数据不一致",
    AgentIssueCode.field_block_type_mismatch: "字段类型与目标 block 类型不匹配",
    AgentIssueCode.multiple_inline_fields: "目标 block 包含多个内联字段",
    AgentIssueCode.label_anchor_not_unique: "标签在目标 block 中无法唯一定位",
    AgentIssueCode.non_default_replace_mode: "非标签后替换需要人工确认",
    AgentIssueCode.low_confidence: "候选置信度低于当前策略阈值",
    AgentIssueCode.agent_discovered_field: "Agent 新发现字段必须人工确认",
    AgentIssueCode.planner_unavailable: "Document Agent 规划器不可用，已保留规则候选",
    AgentIssueCode.planning_budget_exhausted: "Document Agent 未在步骤预算内完成计划",
    AgentIssueCode.tool_budget_exhausted: "Document Agent 工具调用预算已耗尽",
    AgentIssueCode.tool_input_rejected: "Document Agent 工具输入被只读边界拒绝",
    AgentIssueCode.agent_addition_disabled: "当前策略不允许 Agent 新增字段",
    AgentIssueCode.agent_plan_rejected: "Agent 计划未通过确定性验证，已回退规则候选",
    AgentIssueCode.agent_run_timeout: "Document Agent 超过总运行时限，已保留规则候选",
}


def document_snapshot_sha256(blocks: list[DocumentBlock]) -> str:
    payload = [
        block.model_dump(mode="json")
        for block in sorted(blocks, key=lambda item: (item.order_index, item.block_id))
    ]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _issue(
    code: AgentIssueCode,
    severity: AgentIssueSeverity,
    candidate: AgentReviewCandidate | None = None,
) -> AgentIssue:
    return AgentIssue(
        code=code,
        severity=severity,
        message=ISSUE_MESSAGES[code],
        candidate_id=candidate.candidate_id if candidate else None,
        block_uid=candidate.target_block_uid if candidate else None,
    )


def _label_anchor_count(block: DocumentBlock, field_label: str) -> int:
    compact = re.sub(r"\s+", "", normalize_label(field_label))
    if not compact:
        return 0
    label_pattern = r"\s*".join(re.escape(char) for char in compact)
    return len(re.findall(rf"{label_pattern}\s*[：:]", block.text))


def verify_review_plan(
    plan: AgentReviewPlan,
    blocks: list[DocumentBlock],
    policy: AgentPolicy,
) -> AgentReviewPlan:
    issues = list(plan.issues)
    if document_snapshot_sha256(blocks) != plan.document_snapshot_sha256:
        issues.append(_issue(AgentIssueCode.snapshot_mismatch, AgentIssueSeverity.error))

    block_ids = [block.block_id for block in blocks]
    block_uids = [block.block_uid for block in blocks]
    if len(block_ids) != len(set(block_ids)) or len(block_uids) != len(set(block_uids)):
        issues.append(
            _issue(AgentIssueCode.duplicate_snapshot_anchor, AgentIssueSeverity.error)
        )
    by_uid = {block.block_uid: block for block in blocks}

    exact_target_counts = Counter(
        (candidate.target_block_uid, candidate.field_key)
        for candidate in plan.candidates
    )
    fields_by_block: dict[str, set[str]] = defaultdict(set)
    metadata_by_field: dict[str, set[tuple[str, FieldType, bool, ReplaceMode]]] = defaultdict(set)
    for candidate in plan.candidates:
        fields_by_block[candidate.target_block_uid].add(candidate.field_key)
        metadata_by_field[candidate.field_key].add(
            (
                candidate.field_label,
                candidate.field_type,
                candidate.required,
                candidate.replace_mode,
            )
        )

    candidate_review: dict[str, bool] = {}
    for candidate in plan.candidates:
        candidate_issues: list[AgentIssue] = []
        block = by_uid.get(candidate.target_block_uid)
        if block is None:
            candidate_issues.append(
                _issue(AgentIssueCode.target_not_found, AgentIssueSeverity.error, candidate)
            )
        else:
            if block.block_id != candidate.target_block_id:
                candidate_issues.append(
                    _issue(
                        AgentIssueCode.target_version_mismatch,
                        AgentIssueSeverity.error,
                        candidate,
                    )
                )
            if candidate.target_block_uid not in {
                item.block_uid for item in candidate.evidence if item.is_target
            }:
                candidate_issues.append(
                    _issue(
                        AgentIssueCode.target_not_in_evidence,
                        AgentIssueSeverity.error,
                        candidate,
                    )
                )
            block_is_image = block.block_type.value == "image"
            field_is_image = candidate.field_type == FieldType.image
            if block_is_image != field_is_image:
                candidate_issues.append(
                    _issue(
                        AgentIssueCode.field_block_type_mismatch,
                        AgentIssueSeverity.error,
                        candidate,
                    )
                )
            if not block_is_image:
                if len(block.inline_fields) > 1:
                    candidate_issues.append(
                        _issue(
                            AgentIssueCode.multiple_inline_fields,
                            AgentIssueSeverity.review,
                            candidate,
                        )
                    )
                if candidate.replace_mode == ReplaceMode.after_label:
                    if _label_anchor_count(block, candidate.field_label) != 1:
                        candidate_issues.append(
                            _issue(
                                AgentIssueCode.label_anchor_not_unique,
                                AgentIssueSeverity.review,
                                candidate,
                            )
                        )
                else:
                    candidate_issues.append(
                        _issue(
                            AgentIssueCode.non_default_replace_mode,
                            AgentIssueSeverity.review,
                            candidate,
                        )
                    )

        if exact_target_counts[(candidate.target_block_uid, candidate.field_key)] > 1:
            candidate_issues.append(
                _issue(
                    AgentIssueCode.duplicate_target_field,
                    AgentIssueSeverity.error,
                    candidate,
                )
            )
        if len(fields_by_block[candidate.target_block_uid]) > 1:
            candidate_issues.append(
                _issue(
                    AgentIssueCode.multiple_fields_same_block,
                    AgentIssueSeverity.review,
                    candidate,
                )
            )
        if len(metadata_by_field[candidate.field_key]) > 1:
            candidate_issues.append(
                _issue(
                    AgentIssueCode.inconsistent_field_metadata,
                    AgentIssueSeverity.error,
                    candidate,
                )
            )
        if (
            policy.minimum_clear_confidence is not None
            and candidate.confidence < policy.minimum_clear_confidence
        ):
            candidate_issues.append(
                _issue(AgentIssueCode.low_confidence, AgentIssueSeverity.review, candidate)
            )
        if candidate.source == AgentSuggestionSource.agent:
            candidate_issues.append(
                _issue(
                    AgentIssueCode.agent_discovered_field,
                    AgentIssueSeverity.review,
                    candidate,
                )
            )
        issues.extend(candidate_issues)
        candidate_review[candidate.candidate_id] = bool(candidate_issues)

    candidates = [
        candidate.model_copy(
            update={"requires_review": candidate_review.get(candidate.candidate_id, True)}
        )
        for candidate in plan.candidates
    ]
    if any(item.severity == AgentIssueSeverity.error for item in issues):
        status = AgentReviewStatus.rejected
    elif issues:
        status = AgentReviewStatus.needs_review
    else:
        status = AgentReviewStatus.ready_for_review
    return plan.model_copy(update={"status": status, "candidates": candidates, "issues": issues})
