from __future__ import annotations

import asyncio
import io

from docx import Document

from reportflow.agent import (
    AgentAction,
    AgentPolicy,
    AgentReviewStatus,
    DocumentAgent,
    ReadOnlyDocumentTools,
    annotations_from_approved_candidates,
    build_agent_review_plan,
)
from reportflow.models import FieldSuggestion, FieldType, SuggestionTarget
from reportflow.parser import parse_docx
from reportflow.suggestions import build_suggestions


def make_agent_template() -> bytes:
    document = Document()
    document.add_heading("检测报告", level=1)
    document.add_paragraph("公司名称：旧公司")
    document.add_paragraph("备注内容")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "报告日期"
    table.cell(0, 1).text = "报告日期：2026-01-01"
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


class ScriptedPlanner:
    include_document_text = False

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    async def next_action(self, context):
        action = self.actions[min(self.calls, len(self.actions) - 1)]
        self.calls += 1
        return action(context) if callable(action) else action


def test_document_tools_are_read_only_bounded_and_hide_text_by_default():
    parsed = parse_docx(make_agent_template())
    policy = AgentPolicy(max_tool_calls=4, max_search_results=1)
    toolbox = ReadOnlyDocumentTools(
        parsed.blocks,
        policy,
        include_document_text=False,
    )
    company = next(block for block in parsed.blocks if "公司名称" in block.text)

    inspected = toolbox.inspect_block(company.block_uid, context_window=3)
    matches = toolbox.search_blocks("报告日期", limit=20)
    anchor = toolbox.validate_anchor(
        company.block_id,
        company.block_uid,
        FieldType.text.value,
    )

    assert all(item.text == "" for item in inspected)
    assert len(matches) == 1
    assert anchor is True


def test_agent_uses_tools_and_marks_new_fields_for_human_review():
    parsed = parse_docx(make_agent_template())
    company = next(block for block in parsed.blocks if "公司名称" in block.text)
    note = next(block for block in parsed.blocks if block.text == "备注内容")

    def finalize(context):
        rules = [FieldSuggestion.model_validate(item) for item in context["rule_suggestions"]]
        rules.append(
            FieldSuggestion(
                suggestion_id="new_note",
                field_key="note",
                field_label="备注",
                field_type=FieldType.textarea,
                confidence=0.7,
                reason="根据独立备注段落提出候选",
                targets=[
                    SuggestionTarget(
                        block_id=note.block_id,
                        block_uid=note.block_uid,
                        text="",
                    )
                ],
            )
        )
        return AgentAction(action="finalize", suggestions=rules)

    planner = ScriptedPlanner(
        [
            AgentAction(
                action="inspect_block",
                arguments={"block_uid": company.block_uid, "context_window": 1},
            ),
            finalize,
        ]
    )
    result = asyncio.run(
        DocumentAgent(planner=planner).run(parsed.blocks)
    )

    added = next(item for item in result.suggestions if item.field_key == "note")
    assert result.suggestion_source == "rules+agent"
    assert result.run.status == AgentReviewStatus.needs_review
    assert result.run.tool_trace[0].tool_name == "inspect_block"
    assert added.source == "agent"
    assert added.requires_review is True
    assert "agent_added_field" in added.review_reasons
    assert added.evidence_block_uids == [note.block_uid]


def test_agent_rejects_unknown_anchor_and_falls_back_to_rules():
    parsed = parse_docx(make_agent_template())
    proposal = FieldSuggestion(
        suggestion_id="unsafe",
        field_key="unsafe",
        field_label="越界字段",
        targets=[
            SuggestionTarget(
                block_id="missing",
                block_uid="blk_missing",
                text="",
            )
        ],
        confidence=0.9,
    )
    planner = ScriptedPlanner(
        [AgentAction(action="finalize", suggestions=[proposal])]
    )

    result = asyncio.run(
        DocumentAgent(planner=planner).run(parsed.blocks)
    )

    assert result.suggestion_source == "rules"
    assert result.run.status == AgentReviewStatus.needs_review
    assert result.run.fallback_used is True
    assert all(item.field_key != "unsafe" for item in result.suggestions)
    assert "agent_plan_rejected" in {
        issue.code.value for issue in result.run.issues
    }


def test_agent_stops_at_tool_budget_without_looping_forever():
    parsed = parse_docx(make_agent_template())
    company = next(block for block in parsed.blocks if "公司名称" in block.text)
    inspect = AgentAction(
        action="inspect_block",
        arguments={"block_uid": company.block_uid},
    )
    planner = ScriptedPlanner([inspect])
    policy = AgentPolicy(max_steps=5, max_tool_calls=1)

    result = asyncio.run(
        DocumentAgent(policy=policy, planner=planner).run(parsed.blocks)
    )

    assert planner.calls == 2
    assert result.run.status == AgentReviewStatus.needs_review
    assert result.suggestion_source == "rules"
    assert "tool_budget_exhausted" in {
        issue.code.value for issue in result.run.issues
    }
    assert result.run.tool_trace[0].tool_name == "inspect_block"


def test_agent_planner_failure_preserves_rule_candidates():
    parsed = parse_docx(make_agent_template())

    class FailingPlanner:
        include_document_text = False

        async def next_action(self, _context):
            raise TimeoutError("private provider detail")

    result = asyncio.run(
        DocumentAgent(planner=FailingPlanner()).run(parsed.blocks)
    )

    assert result.suggestions
    assert result.suggestion_source == "rules"
    assert result.run.status == AgentReviewStatus.needs_review
    assert "agent_run_timeout" in {
        issue.code.value for issue in result.run.issues
    }
    assert "private provider detail" not in result.model_dump_json()


def test_human_approval_cannot_commit_two_fields_to_one_block():
    document = Document()
    document.add_paragraph("公司名称：旧公司 联系人：旧联系人")
    output = io.BytesIO()
    document.save(output)
    parsed = parse_docx(output.getvalue())

    result = asyncio.run(DocumentAgent().run(parsed.blocks))
    candidate_ids = {item.candidate_id for item in result.run.candidates}

    assert "multiple_fields_same_block" in {
        issue.code.value for issue in result.run.issues
    }
    try:
        annotations_from_approved_candidates(result.run, candidate_ids)
    except ValueError as exc:
        assert "one approved field" in str(exc)
    else:
        raise AssertionError("two fields in one block must not be approved")


def test_review_plan_id_changes_when_candidate_metadata_changes():
    parsed = parse_docx(make_agent_template())
    suggestions = build_suggestions(parsed.blocks)
    original = build_agent_review_plan("version-1", parsed.blocks, suggestions)
    changed_suggestions = list(suggestions)
    changed_suggestions[0] = changed_suggestions[0].model_copy(
        update={"field_label": "已修改的字段标签"}
    )
    changed = build_agent_review_plan(
        "version-1",
        parsed.blocks,
        changed_suggestions,
    )

    assert original.document_snapshot_sha256 == changed.document_snapshot_sha256
    assert original.plan_id != changed.plan_id


def test_planner_index_hides_non_rule_text_until_a_read_only_tool_observes_it():
    parsed = parse_docx(make_agent_template())
    note = next(block for block in parsed.blocks if block.text == "备注内容")

    class ContextCapturingPlanner:
        include_document_text = True

        def __init__(self):
            self.contexts = []

        async def next_action(self, context):
            self.contexts.append(context)
            if len(self.contexts) == 1:
                return AgentAction(
                    action="inspect_block",
                    arguments={"block_uid": note.block_uid, "context_window": 0},
                )
            rules = [
                FieldSuggestion.model_validate(item)
                for item in context["rule_suggestions"]
            ]
            return AgentAction(action="finalize", suggestions=rules)

    planner = ContextCapturingPlanner()
    asyncio.run(DocumentAgent(planner=planner).run(parsed.blocks))

    assert all(item["text"] == "" for item in planner.contexts[0]["block_index"])
    assert planner.contexts[0]["observations"] == []
    assert note.block_uid in {
        item["block_uid"] for item in planner.contexts[0]["exploration_candidates"]
    }
    assert planner.contexts[0]["tool_limits"]["max_context_window"] == 1
    observed = planner.contexts[1]["observations"][0]["result"]
    assert observed[0]["text"] == "备注内容"
    assert note.block_uid not in {
        item["block_uid"] for item in planner.contexts[1]["exploration_candidates"]
    }
