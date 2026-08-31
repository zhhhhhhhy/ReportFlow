from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from ..models import BlockType, DocumentBlock, FieldAnnotation, FieldSuggestion
from ..suggestions import build_suggestions
from .models import (
    AgentAction,
    AgentActionType,
    AgentIssue,
    AgentIssueCode,
    AgentIssueSeverity,
    AgentPolicy,
    AgentReviewCandidate,
    AgentReviewPlan,
    AgentReviewStatus,
    AgentSuggestionResult,
    AgentSuggestionSource,
    AgentToolTrace,
)
from .planner import DocumentPlanner
from .tools import AgentBudgetExceeded, ReadOnlyDocumentTools
from .verifier import ISSUE_MESSAGES, document_snapshot_sha256, verify_review_plan


def _suggestion_source(value: str) -> AgentSuggestionSource:
    if value == "agent":
        return AgentSuggestionSource.agent
    if value in {"llm_refiner", "rules+llm"}:
        return AgentSuggestionSource.rules_llm
    return AgentSuggestionSource.rules


def _candidate_id(
    template_version_id: str,
    suggestion_id: str,
    block_uid: str,
) -> str:
    raw = f"{template_version_id}\x00{suggestion_id}\x00{block_uid}"
    return "arc_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _plan_id(
    template_version_id: str,
    snapshot_sha256: str,
    policy_version: str,
    candidates: list[AgentReviewCandidate],
) -> str:
    candidate_payload = json.dumps(
        [item.model_dump(mode="json") for item in candidates],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    raw = f"{template_version_id}\x00{snapshot_sha256}\x00{policy_version}\x00{candidate_payload}"
    return "arp_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_agent_review_plan(
    template_version_id: str,
    blocks: list[DocumentBlock],
    suggestions: list[FieldSuggestion],
    *,
    source: AgentSuggestionSource | str | None = None,
    policy: AgentPolicy | None = None,
    additional_issues: list[AgentIssue] | None = None,
    pre_tool_trace: list[AgentToolTrace] | None = None,
    strategy: str = "rules_with_verifier",
    fallback_used: bool = False,
    rule_candidate_count: int = 0,
    started_at: datetime | None = None,
) -> AgentReviewPlan:
    """Build one bounded, read-only review attempt over an immutable snapshot."""
    active_policy = policy or AgentPolicy()
    normalized_source = AgentSuggestionSource(source) if source is not None else None
    snapshot_sha256 = document_snapshot_sha256(blocks)
    target_count = sum(len(item.targets) for item in suggestions)
    if target_count > min(
        active_policy.max_candidates,
        active_policy.max_evidence_calls,
    ):
        issue = AgentIssue(
            code=AgentIssueCode.candidate_budget_exceeded,
            severity=AgentIssueSeverity.error,
            message=ISSUE_MESSAGES[AgentIssueCode.candidate_budget_exceeded],
        )
        plan = AgentReviewPlan(
            plan_id=_plan_id(
                template_version_id,
                snapshot_sha256,
                active_policy.policy_version,
                [],
            ),
            template_version_id=template_version_id,
            document_snapshot_sha256=snapshot_sha256,
            policy_version=active_policy.policy_version,
            status=AgentReviewStatus.rejected,
            issues=[*(additional_issues or []), issue],
            tool_trace=pre_tool_trace or [],
            strategy=strategy,
            fallback_used=fallback_used,
            rule_candidate_count=rule_candidate_count,
            final_suggestion_count=0,
            started_at=started_at,
            completed_at=datetime.now(timezone.utc),
        )
        return verify_review_plan(plan, blocks, active_policy)

    tools = ReadOnlyDocumentTools(
        blocks,
        active_policy,
        include_document_text=True,
        max_tool_calls=active_policy.max_evidence_calls,
    )
    candidates: list[AgentReviewCandidate] = []
    for suggestion in suggestions:
        candidate_source = normalized_source or _suggestion_source(suggestion.source)
        for target in suggestion.targets:
            evidence = tools.inspect_block(
                target.block_uid,
                context_window=active_policy.context_window,
            )
            candidates.append(
                AgentReviewCandidate(
                    candidate_id=_candidate_id(
                        template_version_id,
                        suggestion.suggestion_id,
                        target.block_uid,
                    ),
                    suggestion_id=suggestion.suggestion_id,
                    source=candidate_source,
                    field_key=suggestion.field_key,
                    field_label=suggestion.field_label,
                    field_type=suggestion.field_type,
                    required=suggestion.required,
                    replace_mode=suggestion.replace_mode,
                    target_block_id=target.block_id,
                    target_block_uid=target.block_uid,
                    confidence=suggestion.confidence,
                    reason=suggestion.reason,
                    evidence=evidence,
                )
            )

    combined_trace = [*(pre_tool_trace or []), *tools.trace]
    combined_trace = [
        item.model_copy(update={"sequence": sequence})
        for sequence, item in enumerate(combined_trace, start=1)
    ]
    plan = AgentReviewPlan(
        plan_id=_plan_id(
            template_version_id,
            snapshot_sha256,
            active_policy.policy_version,
            candidates,
        ),
        template_version_id=template_version_id,
        document_snapshot_sha256=snapshot_sha256,
        policy_version=active_policy.policy_version,
        status=AgentReviewStatus.ready_for_review,
        candidates=candidates,
        issues=additional_issues or [],
        tool_trace=combined_trace,
        strategy=strategy,
        fallback_used=fallback_used,
        rule_candidate_count=rule_candidate_count,
        final_suggestion_count=len(suggestions),
        started_at=started_at,
        completed_at=datetime.now(timezone.utc),
    )
    return verify_review_plan(plan, blocks, active_policy)


def annotations_from_approved_candidates(
    plan: AgentReviewPlan,
    approved_candidate_ids: set[str],
) -> list[FieldAnnotation]:
    """Map only explicit human approvals into the existing persistence contract."""
    if plan.status == AgentReviewStatus.rejected:
        raise ValueError("Rejected Agent review plans cannot be approved")
    by_id = {item.candidate_id: item for item in plan.candidates}
    unknown = approved_candidate_ids - set(by_id)
    if unknown:
        raise ValueError("Unknown Agent review candidate")
    error_candidates = {
        item.candidate_id
        for item in plan.issues
        if item.candidate_id and item.severity == AgentIssueSeverity.error
    }
    if approved_candidate_ids & error_candidates:
        raise ValueError("Invalid Agent review candidate cannot be approved")

    approved = [
        candidate
        for candidate in plan.candidates
        if candidate.candidate_id in approved_candidate_ids
    ]
    block_uids = [candidate.target_block_uid for candidate in approved]
    if len(block_uids) != len(set(block_uids)):
        raise ValueError("Only one approved field is allowed per block")
    return [
        FieldAnnotation(
            block_id=candidate.target_block_id,
            block_uid=candidate.target_block_uid,
            field_key=candidate.field_key,
            field_label=candidate.field_label,
            field_type=candidate.field_type,
            required=candidate.required,
            replace_mode=candidate.replace_mode,
            description="",
        )
        for candidate in approved
    ]


class DocumentAgent:
    """Bounded observe/act/review orchestration over an immutable block snapshot."""

    def __init__(
        self,
        *,
        policy: AgentPolicy | None = None,
        planner: DocumentPlanner | None = None,
        refiner: Any | None = None,
    ) -> None:
        self.policy = policy or AgentPolicy()
        self.planner = planner
        self.refiner = refiner

    @staticmethod
    def _safe_arguments(arguments: dict[str, Any]) -> dict[str, str | int | None]:
        safe: dict[str, str | int | None] = {}
        for key in (
            "block_id",
            "block_uid",
            "context_window",
            "query",
            "section_title",
            "block_type",
            "field_type",
            "limit",
        ):
            value = arguments.get(key)
            if isinstance(value, (str, int)) or value is None:
                safe[key] = value
            elif key in arguments:
                safe[key] = type(value).__name__
        return safe

    @staticmethod
    def _rules(
        blocks: list[DocumentBlock],
        existing_annotations: list[FieldAnnotation],
    ) -> list[FieldSuggestion]:
        return [
            item.model_copy(
                update={
                    "source": "rules",
                    "evidence_block_uids": [
                        target.block_uid for target in item.targets
                    ],
                    "requires_review": False,
                    "review_reasons": [],
                }
            )
            for item in build_suggestions(blocks, existing_annotations)
        ]

    @staticmethod
    def _planner_context(
        rules: list[FieldSuggestion],
        tools: ReadOnlyDocumentTools,
        observations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        suggestions = [item.model_dump(mode="json") for item in rules]
        if not tools.include_document_text:
            for item in suggestions:
                for target in item.get("targets", []):
                    target["text"] = ""
        block_index = [item.model_dump(mode="json") for item in tools.block_index()]
        # The index is a directory, not a free full-document read. Even when
        # document text is approved for the planner, non-rule text must be
        # observed through a bounded read-only tool so calls remain meaningful
        # and auditable.
        for item in block_index:
            item["text"] = ""
            item["context"] = {}
        rule_target_uids = {
            target.block_uid for suggestion in rules for target in suggestion.targets
        }
        observed_uids: set[str] = set()
        for observation in observations:
            result = observation.get("result")
            if isinstance(result, list):
                for item in result:
                    if isinstance(item, dict) and isinstance(item.get("block_uid"), str):
                        observed_uids.add(item["block_uid"])
        exploration_candidates = [
            {
                "block_id": item["block_id"],
                "block_uid": item["block_uid"],
                "block_type": item["block_type"],
                "order_index": item["order_index"],
                "page_index": item["page_index"],
                "section_title": item["section_title"],
            }
            for item in block_index
            if item["block_uid"] not in rule_target_uids
            and item["block_uid"] not in observed_uids
        ]
        return {
            "rule_suggestions": suggestions,
            "block_index": block_index,
            "exploration_candidates": exploration_candidates,
            "tool_limits": {"max_context_window": tools.policy.context_window},
            "observations": list(observations),
        }

    @staticmethod
    def _agent_suggestion_id(suggestion: FieldSuggestion) -> str:
        raw = suggestion.field_key + "|" + "|".join(
            target.block_uid for target in suggestion.targets
        )
        return "sug_agent_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def _merge_agent_suggestions(
        self,
        rules: list[FieldSuggestion],
        proposals: list[FieldSuggestion],
    ) -> tuple[list[FieldSuggestion], list[AgentIssue], bool]:
        rules_by_id = {item.suggestion_id: item for item in rules}
        merged = dict(rules_by_id)
        issues: list[AgentIssue] = []
        accepted = False
        for proposal in proposals[: self.policy.max_agent_suggestions]:
            original = rules_by_id.get(proposal.suggestion_id)
            if original is None and not self.policy.allow_agent_additions:
                issues.append(
                    AgentIssue(
                        code=AgentIssueCode.agent_addition_disabled,
                        severity=AgentIssueSeverity.review,
                        message=ISSUE_MESSAGES[AgentIssueCode.agent_addition_disabled],
                    )
                )
                continue
            suggestion_id = (
                original.suggestion_id
                if original is not None
                else self._agent_suggestion_id(proposal)
            )
            target_changed = original is None or {
                target.block_uid for target in original.targets
            } != {target.block_uid for target in proposal.targets}
            key_changed = original is not None and original.field_key != proposal.field_key
            proposal_changed = original is None or proposal.model_copy(
                update={
                    "source": original.source,
                    "evidence_block_uids": original.evidence_block_uids,
                    "requires_review": original.requires_review,
                    "review_reasons": original.review_reasons,
                }
            ) != original
            if not proposal_changed:
                continue
            reasons = list(proposal.review_reasons)
            if original is None:
                reasons.append("agent_added_field")
            if target_changed:
                reasons.append("agent_changed_target")
            if key_changed:
                reasons.append("agent_changed_field_key")
            if self.policy.require_review_for_agent_changes:
                reasons.append("agent_change_requires_review")
            normalized = proposal.model_copy(
                update={
                    "suggestion_id": suggestion_id,
                    "source": "agent",
                    "evidence_block_uids": list(
                        dict.fromkeys(
                            proposal.evidence_block_uids
                            or [target.block_uid for target in proposal.targets]
                        )
                    ),
                    "requires_review": bool(reasons),
                    "review_reasons": list(dict.fromkeys(reasons)),
                }
            )
            merged[suggestion_id] = normalized
            accepted = True
        return list(merged.values()), issues, accepted

    def _execute_action(
        self,
        tools: ReadOnlyDocumentTools,
        action: AgentAction,
    ) -> Any:
        arguments = action.arguments
        if action.action == AgentActionType.inspect_block:
            return [
                item.model_dump(mode="json")
                for item in tools.inspect_block(
                    str(arguments.get("block_uid", "")),
                    context_window=int(arguments.get("context_window", 1)),
                )
            ]
        if action.action == AgentActionType.search_blocks:
            raw_type = arguments.get("block_type")
            block_type = BlockType(raw_type) if raw_type else None
            return [
                item.model_dump(mode="json")
                for item in tools.search_blocks(
                    str(arguments.get("query", "")),
                    block_type=block_type,
                    section_title=(
                        str(arguments["section_title"])
                        if arguments.get("section_title")
                        else None
                    ),
                    limit=int(arguments.get("limit", self.policy.max_search_results)),
                )
            ]
        if action.action == AgentActionType.validate_anchor:
            return {
                "valid": tools.validate_anchor(
                    str(arguments.get("block_id", "")),
                    str(arguments.get("block_uid", "")),
                    str(arguments.get("field_type", "")),
                )
            }
        raise ValueError("finalize is not a tool call")

    async def run(
        self,
        blocks: list[DocumentBlock],
        existing_annotations: list[FieldAnnotation] | None = None,
        *,
        template_version_id: str = "local-template",
    ) -> AgentSuggestionResult:
        started = datetime.now(timezone.utc)
        rules = self._rules(blocks, existing_annotations or [])
        suggestions = rules
        source = "rules"
        strategy = "rules_with_verifier"
        fallback_used = False
        issues: list[AgentIssue] = []
        planner_trace: list[AgentToolTrace] = []

        if self.planner is not None:
            strategy = "tool_planner"
            tools = ReadOnlyDocumentTools(
                blocks,
                self.policy,
                include_document_text=bool(
                    getattr(self.planner, "include_document_text", False)
                ),
                max_tool_calls=self.policy.max_tool_calls,
            )
            observations: list[dict[str, Any]] = []
            finalized = False
            planner_failed = False
            budget_exhausted = False
            deadline = (
                asyncio.get_running_loop().time() + self.policy.max_run_seconds
            )
            for _step in range(self.policy.max_steps):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    fallback_used = True
                    budget_exhausted = True
                    issues.append(
                        AgentIssue(
                            code=AgentIssueCode.agent_run_timeout,
                            severity=AgentIssueSeverity.review,
                            message=ISSUE_MESSAGES[AgentIssueCode.agent_run_timeout],
                        )
                    )
                    break
                try:
                    action = await asyncio.wait_for(
                        self.planner.next_action(
                            self._planner_context(rules, tools, observations)
                        ),
                        timeout=remaining,
                    )
                except TimeoutError:
                    planner_failed = True
                    fallback_used = True
                    issues.append(
                        AgentIssue(
                            code=AgentIssueCode.agent_run_timeout,
                            severity=AgentIssueSeverity.review,
                            message=ISSUE_MESSAGES[AgentIssueCode.agent_run_timeout],
                        )
                    )
                    break
                except Exception:  # noqa: BLE001
                    planner_failed = True
                    fallback_used = True
                    issues.append(
                        AgentIssue(
                            code=AgentIssueCode.planner_unavailable,
                            severity=AgentIssueSeverity.review,
                            message=ISSUE_MESSAGES[AgentIssueCode.planner_unavailable],
                        )
                    )
                    break
                if action.action == AgentActionType.finalize:
                    suggestions, merge_issues, accepted = self._merge_agent_suggestions(
                        rules,
                        action.suggestions,
                    )
                    issues.extend(merge_issues)
                    source = "rules+agent" if accepted else "rules"
                    finalized = True
                    break
                try:
                    result = self._execute_action(tools, action)
                except AgentBudgetExceeded:
                    budget_exhausted = True
                    fallback_used = True
                    issues.append(
                        AgentIssue(
                            code=AgentIssueCode.tool_budget_exhausted,
                            severity=AgentIssueSeverity.review,
                            message=ISSUE_MESSAGES[AgentIssueCode.tool_budget_exhausted],
                        )
                    )
                    break
                except Exception:  # noqa: BLE001
                    issues.append(
                        AgentIssue(
                            code=AgentIssueCode.tool_input_rejected,
                            severity=AgentIssueSeverity.review,
                            message=ISSUE_MESSAGES[AgentIssueCode.tool_input_rejected],
                        )
                    )
                    result = {"error_code": "tool_input_rejected"}
                observations.append(
                    {
                        "action": action.action.value,
                        "arguments": self._safe_arguments(action.arguments),
                        "result": result,
                    }
                )
            planner_trace = tools.trace
            if not finalized and not planner_failed and not budget_exhausted:
                fallback_used = True
                issues.append(
                    AgentIssue(
                        code=AgentIssueCode.planning_budget_exhausted,
                        severity=AgentIssueSeverity.review,
                        message=ISSUE_MESSAGES[AgentIssueCode.planning_budget_exhausted],
                    )
                )
            if not finalized:
                suggestions = rules
                source = "rules"
        elif self.refiner is not None:
            strategy = "rules_with_refiner"
            try:
                refined, accepted = await self.refiner.refine_with_outcome(rules)
            except Exception:  # noqa: BLE001
                fallback_used = True
                issues.append(
                    AgentIssue(
                        code=AgentIssueCode.planner_unavailable,
                        severity=AgentIssueSeverity.review,
                        message=ISSUE_MESSAGES[AgentIssueCode.planner_unavailable],
                    )
                )
            else:
                if accepted:
                    rules_by_id = {item.suggestion_id: item for item in rules}
                    suggestions = [
                        item.model_copy(update={"source": "llm_refiner"})
                        if item != rules_by_id.get(item.suggestion_id)
                        else item
                        for item in refined
                    ]
                    source = "rules+llm"

        plan = build_agent_review_plan(
            template_version_id,
            blocks,
            suggestions,
            policy=self.policy,
            additional_issues=issues,
            pre_tool_trace=planner_trace,
            strategy=strategy,
            fallback_used=fallback_used,
            rule_candidate_count=len(rules),
            started_at=started,
        )
        if plan.status == AgentReviewStatus.rejected and source != "rules":
            fallback_used = True
            source = "rules"
            suggestions = rules
            plan = build_agent_review_plan(
                template_version_id,
                blocks,
                suggestions,
                policy=self.policy,
                additional_issues=[
                    AgentIssue(
                        code=AgentIssueCode.agent_plan_rejected,
                        severity=AgentIssueSeverity.review,
                        message=ISSUE_MESSAGES[AgentIssueCode.agent_plan_rejected],
                    )
                ],
                pre_tool_trace=planner_trace,
                strategy=strategy,
                fallback_used=True,
                rule_candidate_count=len(rules),
                started_at=started,
            )
        return AgentSuggestionResult(
            suggestions=suggestions,
            suggestion_source=source,
            run=plan,
        )
