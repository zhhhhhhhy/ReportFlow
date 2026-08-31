from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Inches

from .agent import (
    AgentActionType,
    AgentPolicy,
    DocumentAgent,
    OpenAICompatibleDocumentPlanner,
)
from .config import Settings
from .llm_refiner import OpenAICompatibleRefiner
from .models import FieldType
from .parser import parse_docx
from .suggestions import build_suggestions, make_field_key, normalize_label


DATASET_VERSION = "synthetic-complex-v1"
METHODS = ("rules", "one_shot_llm", "document_agent")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@dataclass(frozen=True)
class PendingGold:
    label: str
    field_type: FieldType
    anchor_text: str = ""
    image_context: str = ""


STANDARD_FIELD_SETS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("公司名称", "远航检测有限公司"), ("报告日期", "2026-08-01"), ("联系电话", "021-55550001")),
    (("项目名称", "园区环境评估"), ("检测日期", "2026-08-02"), ("报告编号", "RF-2026-002")),
    (("样品名称", "复合材料试片"), ("样品编号", "SP-003"), ("数量", "12")),
    (("委托单位", "启明研究院"), ("检验日期", "2026-08-04"), ("规格型号", "QX-400")),
)

DISCOVERY_FIELD_SETS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("负责人", "张宁"), ("风险等级", "中")),
    (("审核人", "李然"), ("执行标准", "GB/T 19001")),
    (("批准人", "周琪"), ("复核意见", "同意发布")),
    (("采样频次", "每周一次"), ("有效期限", "十二个月")),
)


def _field_type(label: str, *, image: bool = False) -> FieldType:
    if image:
        return FieldType.image
    if "日期" in label or "时间" in label:
        return FieldType.date
    if any(token in label for token in ("数量", "金额", "价格", "比例", "面积", "重量")):
        return FieldType.number
    return FieldType.text


def _add_field_paragraph(
    document: Document,
    fields: list[PendingGold],
    label: str,
    value: str,
) -> None:
    paragraph = document.add_paragraph()
    paragraph.add_run(f"{label}：").bold = True
    paragraph.add_run(value)
    fields.append(
        PendingGold(
            label=label,
            field_type=_field_type(label),
            anchor_text=f"{label}：{value}",
        )
    )


def _add_field_cell(
    cell: Any,
    fields: list[PendingGold],
    label: str,
    value: str,
) -> None:
    cell.text = f"{label}：{value}"
    fields.append(
        PendingGold(
            label=label,
            field_type=_field_type(label),
            anchor_text=f"{label}：{value}",
        )
    )


def _add_image_field(
    document: Document,
    fields: list[PendingGold],
    label: str,
) -> None:
    document.add_paragraph(label)
    run = document.add_paragraph().add_run()
    run.add_picture(io.BytesIO(PNG), width=Inches(0.25))
    fields.append(
        PendingGold(
            label=label,
            field_type=FieldType.image,
            image_context=label,
        )
    )


def _case_paragraph(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 项目基本信息", level=1)
    document.add_paragraph("本页同时包含普通字段、语义字段和多 run 文本。")
    for label, value in (*STANDARD_FIELD_SETS[variant], *DISCOVERY_FIELD_SETS[variant]):
        _add_field_paragraph(document, fields, label, value)
    document.add_paragraph("填写完成后由项目负责人确认。")
    return document, fields, ["paragraphs", "mixed-runs", "semantic-fields"]


def _case_table(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 表格化信息", level=1)
    table = document.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    table.cell(0, 0).text = "字段组"
    table.cell(0, 1).text = "填写内容"
    pairs = (*STANDARD_FIELD_SETS[variant], *DISCOVERY_FIELD_SETS[variant])
    for index, (label, value) in enumerate(pairs, start=1):
        cells = table.add_row().cells
        cells[0].text = f"第 {index} 项"
        _add_field_cell(cells[1], fields, label, value)
    document.add_paragraph("2 备注")
    document.add_paragraph("表格内字段的锚点必须落在实际值单元格。")
    return document, fields, ["tables", "cell-anchors", "semantic-fields"]


def _case_multisection(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 业务信息", level=1)
    for label, value in STANDARD_FIELD_SETS[variant]:
        _add_field_paragraph(document, fields, label, value)
    break_paragraph = document.add_paragraph()
    break_paragraph.add_run().add_break(WD_BREAK.PAGE)
    document.add_heading("2 审核与控制", level=1)
    document.add_paragraph("以下项目通常需要人工确认。")
    for label, value in DISCOVERY_FIELD_SETS[variant]:
        _add_field_paragraph(document, fields, label, value)
    return document, fields, ["multi-section", "page-break", "semantic-fields"]


def _case_image(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 图文报告", level=1)
    for label, value in STANDARD_FIELD_SETS[variant]:
        _add_field_paragraph(document, fields, label, value)
    _add_image_field(document, fields, "现场照片")
    for label, value in DISCOVERY_FIELD_SETS[variant]:
        _add_field_paragraph(document, fields, label, value)
    return document, fields, ["images", "paragraphs", "semantic-fields"]


def _case_dense_inline(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 紧凑表头", level=1)
    pairs = (*STANDARD_FIELD_SETS[variant], *DISCOVERY_FIELD_SETS[variant])
    text = "  ".join(f"{label}：{value}" for label, value in pairs)
    document.add_paragraph(text)
    for label, _value in pairs:
        fields.append(
            PendingGold(
                label=label,
                field_type=_field_type(label),
                anchor_text=text,
            )
        )
    document.add_paragraph("同一段落存在多个候选，必须进入复核。")
    return document, fields, ["dense-inline", "multi-field-anchor", "semantic-fields"]


def _case_mixed(variant: int) -> tuple[Document, list[PendingGold], list[str]]:
    document = Document()
    fields: list[PendingGold] = []
    document.add_heading("1 综合模板", level=1)
    table = document.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    for cell, heading in zip(table.rows[0].cells, ("序号", "项目", "内容"), strict=True):
        cell.text = heading
    for index, (label, value) in enumerate(STANDARD_FIELD_SETS[variant], start=1):
        cells = table.add_row().cells
        cells[0].text = str(index)
        cells[1].text = label
        _add_field_cell(cells[2], fields, label, value)
    document.add_heading("2 补充审核", level=1)
    for label, value in DISCOVERY_FIELD_SETS[variant]:
        _add_field_paragraph(document, fields, label, value)
    _add_image_field(document, fields, "报告图片")
    return document, fields, ["mixed-layout", "tables", "images", "semantic-fields"]


CASE_BUILDERS = (
    ("paragraph", _case_paragraph),
    ("table", _case_table),
    ("multisection", _case_multisection),
    ("image", _case_image),
    ("dense", _case_dense_inline),
    ("mixed", _case_mixed),
)


def _match_anchor(blocks: Iterable[Any], pending: PendingGold) -> Any:
    if pending.image_context:
        matches = [
            block
            for block in blocks
            if block.block_type.value == "image"
            and str(block.context.get("previous_paragraph", "")) == pending.image_context
        ]
    else:
        matches = [block for block in blocks if block.text == pending.anchor_text]
    if len(matches) != 1:
        raise ValueError(
            f"gold anchor is not unique for {pending.label}: {len(matches)} matches"
        )
    return matches[0]


def generate_dataset(root: Path) -> dict[str, Any]:
    fixtures = root / "fixtures"
    fixtures.mkdir(parents=True, exist_ok=True)
    cases: list[dict[str, Any]] = []
    for group_index, (layout, builder) in enumerate(CASE_BUILDERS, start=1):
        for variant in range(4):
            case_id = f"C{group_index:02d}-{variant + 1:02d}-{layout}"
            document, pending_fields, tags = builder(variant)
            path = fixtures / f"{case_id}.docx"
            document.save(path)
            content = path.read_bytes()
            parsed = parse_docx(content, path.name)
            rules = build_suggestions(parsed.blocks)
            gold_fields = []
            for pending in pending_fields:
                anchor = _match_anchor(parsed.blocks, pending)
                normalized = normalize_label(pending.label)
                rule_recalled = any(
                    normalize_label(item.field_label) == normalized
                    and any(target.block_uid == anchor.block_uid for target in item.targets)
                    for item in rules
                )
                gold_fields.append(
                    {
                        "field_label": pending.label,
                        "field_key": make_field_key(pending.label, pending.field_type),
                        "field_type": pending.field_type.value,
                        "target_block_id": anchor.block_id,
                        "target_block_uid": anchor.block_uid,
                        "rule_recalled": rule_recalled,
                    }
                )
            cases.append(
                {
                    "case_id": case_id,
                    "layout": layout,
                    "tags": tags,
                    "docx_path": str(path.relative_to(root)),
                    "docx_sha256": hashlib.sha256(content).hexdigest(),
                    "block_count": len(parsed.blocks),
                    "gold_fields": gold_fields,
                }
            )
    manifest = {
        "dataset_version": DATASET_VERSION,
        "dataset_kind": "synthetic-controlled",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "case_count": len(cases),
        "gold_field_count": sum(len(item["gold_fields"]) for item in cases),
        "limitations": [
            "All templates are generated and contain no customer data.",
            "This benchmark does not substitute for anonymized real-business templates.",
            "Primary metrics score parser-visible anchors only.",
            "Subagent review is a proxy review, not a human gold annotation.",
        ],
        "cases": cases,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


class CountingRefiner(OpenAICompatibleRefiner):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.request_count = 0

    async def _request(self, prompt_content: str) -> dict[str, Any]:
        self.request_count += 1
        return await super()._request(prompt_content)


class CountingPlanner(OpenAICompatibleDocumentPlanner):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.request_count = 0
        self.action_names: list[str] = []

    async def next_action(self, context: dict[str, Any]):
        self.request_count += 1
        action = await super().next_action(context)
        self.action_names.append(action.action.value)
        return action


def _provider_kwargs(settings: Settings) -> dict[str, Any]:
    if settings.deepseek_api_key is None:
        raise RuntimeError("DEEPSEEK_API_KEY is required for LLM benchmark methods")
    return {
        "endpoint": settings.deepseek_base_url,
        "model": settings.deepseek_model,
        "api_key": settings.deepseek_api_key.get_secret_value(),
        "timeout": settings.deepseek_timeout_seconds,
        "max_prompt_bytes": settings.deepseek_max_prompt_bytes,
        "max_response_bytes": settings.deepseek_max_response_bytes,
        "max_concurrent_requests": 1,
        "acquire_timeout_seconds": settings.deepseek_acquire_timeout_seconds,
        "trust_env_proxy": settings.deepseek_trust_env_proxy,
    }


async def _evaluate_one(
    case: dict[str, Any],
    root: Path,
    method: str,
    settings: Settings,
    policy: AgentPolicy,
) -> dict[str, Any]:
    started = time.perf_counter()
    content = (root / case["docx_path"]).read_bytes()
    parsed = parse_docx(content, Path(case["docx_path"]).name)
    model_calls = 0
    planner_actions: list[str] = []
    if method == "rules":
        result = await DocumentAgent(policy=policy).run(
            parsed.blocks,
            template_version_id=case["case_id"],
        )
    elif method == "one_shot_llm":
        refiner = CountingRefiner(
            **_provider_kwargs(settings),
            send_document_text=True,
            circuit_failure_threshold=settings.deepseek_circuit_failure_threshold,
            circuit_open_seconds=settings.deepseek_circuit_open_seconds,
        )
        result = await DocumentAgent(policy=policy, refiner=refiner).run(
            parsed.blocks,
            template_version_id=case["case_id"],
        )
        model_calls = refiner.request_count
    elif method == "document_agent":
        planner = CountingPlanner(
            **_provider_kwargs(settings),
            include_document_text=True,
        )
        result = await DocumentAgent(policy=policy, planner=planner).run(
            parsed.blocks,
            template_version_id=case["case_id"],
        )
        model_calls = planner.request_count
        planner_actions = planner.action_names
    else:
        raise ValueError(f"unknown benchmark method: {method}")

    run_payload = result.run.model_dump(mode="json")
    candidate_target_count = len(run_payload.get("candidates", []))
    trace_count = len(run_payload.get("tool_trace", []))
    inferred_planner_tools = max(0, trace_count - candidate_target_count)
    if method == "document_agent":
        planner_tool_calls = sum(
            action != AgentActionType.finalize.value for action in planner_actions
        )
        # Keep an explicit consistency signal; verifier evidence calls are not
        # planner tool calls and must not inflate the metric.
        trace_consistent = planner_tool_calls == inferred_planner_tools
    else:
        planner_tool_calls = 0
        trace_consistent = inferred_planner_tools == 0
    if method == "one_shot_llm":
        method_fallback = bool(run_payload.get("fallback_used")) or (
            model_calls > 0 and result.suggestion_source == "rules"
        )
    elif method == "document_agent":
        method_fallback = bool(run_payload.get("fallback_used"))
    else:
        method_fallback = False
    return {
        "dataset_version": DATASET_VERSION,
        "case_id": case["case_id"],
        "method": method,
        "status": "completed",
        "suggestion_source": result.suggestion_source,
        "latency_seconds": round(time.perf_counter() - started, 6),
        "model_calls": model_calls,
        "planner_actions": planner_actions,
        "planner_tool_calls": planner_tool_calls,
        "trace_consistent": trace_consistent,
        "method_fallback": method_fallback,
        "suggestions": [item.model_dump(mode="json") for item in result.suggestions],
        "agent_run": run_payload,
    }


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    values = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            values.append(json.loads(line))
    return values


async def run_benchmark(
    root: Path,
    results_dir: Path,
    methods: tuple[str, ...],
    *,
    env_file: Path,
    max_steps: int,
    max_tool_calls: int,
    max_run_seconds: float,
    limit: int | None = None,
) -> None:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("dataset_version") != DATASET_VERSION:
        raise RuntimeError("benchmark dataset version mismatch")
    settings = Settings(_env_file=env_file)
    policy = AgentPolicy(
        policy_version="benchmark-agent-v3",
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        max_run_seconds=max_run_seconds,
        max_search_results=8,
        context_window=3,
        max_candidates=500,
        max_evidence_calls=500,
    )
    cases = manifest["cases"][:limit] if limit else manifest["cases"]
    results_dir.mkdir(parents=True, exist_ok=True)
    raw_path = results_dir / "raw_results.jsonl"
    existing = {
        (item.get("case_id"), item.get("method")) for item in _load_jsonl(raw_path)
    }
    for method in methods:
        if method not in METHODS:
            raise ValueError(f"unsupported method: {method}")
        for case in cases:
            key = (case["case_id"], method)
            if key in existing:
                continue
            try:
                row = await _evaluate_one(case, root, method, settings, policy)
            except Exception as exc:  # noqa: BLE001
                row = {
                    "dataset_version": DATASET_VERSION,
                    "case_id": case["case_id"],
                    "method": method,
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "method_fallback": True,
                    "latency_seconds": None,
                    "model_calls": 0,
                    "planner_actions": [],
                    "planner_tool_calls": 0,
                    "trace_consistent": False,
                    "suggestions": [],
                    "agent_run": {"candidates": [], "issues": []},
                }
            with raw_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            print(
                f"BENCHMARK_CASE method={method} case={case['case_id']} "
                f"status={row['status']} model_calls={row['model_calls']} "
                f"tool_calls={row['planner_tool_calls']} fallback={row['method_fallback']}"
            )


def _normalized_label(value: str) -> str:
    return "".join(normalize_label(value).casefold().split())


def _candidate_key(candidate: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _normalized_label(str(candidate.get("field_label", ""))),
        str(candidate.get("target_block_uid", "")),
        str(candidate.get("field_type", "")),
    )


def _score_method(
    method: str,
    cases: list[dict[str, Any]],
    rows_by_case_method: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    gold_total = 0
    recalled = 0
    anchor_correct = 0
    discovery_total = 0
    discovery_recalled = 0
    prediction_total = 0
    prediction_matched = 0
    review_total = 0
    fallback_cases = 0
    error_cases = 0
    tool_calls = []
    tool_attempts = []
    model_calls = []
    latencies = []
    trace_inconsistencies = 0
    for case in cases:
        row = rows_by_case_method.get((case["case_id"], method))
        if row is None:
            continue
        if row.get("status") != "completed":
            error_cases += 1
        if row.get("method_fallback"):
            fallback_cases += 1
        run = row.get("agent_run", {})
        candidates = run.get("candidates", [])
        if method == "document_agent":
            # The persisted action list includes a call rejected at the budget
            # boundary. Count only calls that actually reached the read-only
            # toolbox; verifier evidence calls are one per candidate and are
            # excluded from the planner metric.
            trace_count = len(run.get("tool_trace", []))
            tool_calls.append(max(0, trace_count - len(candidates)))
            tool_attempts.append(int(row.get("planner_tool_calls") or 0))
        else:
            tool_calls.append(0)
            tool_attempts.append(0)
        model_calls.append(int(row.get("model_calls") or 0))
        if row.get("latency_seconds") is not None:
            latencies.append(float(row["latency_seconds"]))
        if not row.get("trace_consistent", True):
            trace_inconsistencies += 1
        unique_predictions = {_candidate_key(item): item for item in candidates}
        prediction_total += len(unique_predictions)
        review_total += sum(bool(item.get("requires_review")) for item in unique_predictions.values())
        gold_by_label = {
            _normalized_label(item["field_label"]): item for item in case["gold_fields"]
        }
        matched_prediction_keys = set()
        for gold_label, gold in gold_by_label.items():
            gold_total += 1
            if not gold["rule_recalled"]:
                discovery_total += 1
            matches = [
                (key, candidate)
                for key, candidate in unique_predictions.items()
                if key[0] == gold_label
            ]
            if not matches:
                continue
            recalled += 1
            if not gold["rule_recalled"]:
                discovery_recalled += 1
            matched_prediction_keys.update(key for key, _candidate in matches)
            if any(
                candidate.get("target_block_uid") == gold["target_block_uid"]
                for _key, candidate in matches
            ):
                anchor_correct += 1
        prediction_matched += len(matched_prediction_keys)
    case_count = sum(
        (case["case_id"], method) in rows_by_case_method for case in cases
    )
    ratio = lambda numerator, denominator: (numerator / denominator) if denominator else 0.0
    return {
        "method": method,
        "case_count": case_count,
        "field_recall": ratio(recalled, gold_total),
        "anchor_accuracy": ratio(anchor_correct, recalled),
        "new_field_discovery_rate": ratio(discovery_recalled, discovery_total),
        "field_precision": ratio(prediction_matched, prediction_total),
        "review_queue_rate": ratio(review_total, prediction_total),
        "average_planner_tool_calls": ratio(sum(tool_calls), len(tool_calls)),
        "average_planner_tool_attempts": ratio(
            sum(tool_attempts), len(tool_attempts)
        ),
        "average_model_calls": ratio(sum(model_calls), len(model_calls)),
        "failure_fallback_rate": ratio(fallback_cases, case_count),
        "error_case_rate": ratio(error_cases, case_count),
        "average_latency_seconds": ratio(sum(latencies), len(latencies)),
        "trace_inconsistency_count": trace_inconsistencies,
        "counts": {
            "gold_fields": gold_total,
            "recalled_fields": recalled,
            "anchor_correct": anchor_correct,
            "discovery_gold_fields": discovery_total,
            "discovery_recalled": discovery_recalled,
            "predictions": prediction_total,
            "review_queued": review_total,
            "fallback_cases": fallback_cases,
            "error_cases": error_cases,
        },
    }


def _build_review_files(
    rows: list[dict[str, Any]],
    results_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, str]]]]:
    packets: dict[str, dict[str, Any]] = {}
    index: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        if row.get("status") != "completed":
            continue
        run = row.get("agent_run", {})
        for candidate in run.get("candidates", []):
            if not candidate.get("requires_review"):
                continue
            evidence = [
                {
                    "block_id": item.get("block_id"),
                    "block_uid": item.get("block_uid"),
                    "block_type": item.get("block_type"),
                    "order_index": item.get("order_index"),
                    "page_index": item.get("page_index"),
                    "section_title": item.get("section_title"),
                    "text": item.get("text"),
                    "context": item.get("context", {}),
                    "is_target": item.get("is_target", False),
                }
                for item in candidate.get("evidence", [])
            ]
            blind_payload = {
                "document_alias": row["case_id"],
                "snapshot_sha256": run.get("document_snapshot_sha256"),
                "field_label": candidate.get("field_label"),
                "field_type": candidate.get("field_type"),
                "replace_mode": candidate.get("replace_mode"),
                "target": {
                    "block_id": candidate.get("target_block_id"),
                    "block_uid": candidate.get("target_block_uid"),
                },
                "evidence": evidence,
                "packet_complete": True,
                "truncation_reasons": [],
            }
            encoded = json.dumps(
                blind_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            review_id = "rev_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
            packets[review_id] = {"review_id": review_id, **blind_payload}
            index.setdefault(review_id, []).append(
                {
                    "case_id": row["case_id"],
                    "method": row["method"],
                    "candidate_id": str(candidate.get("candidate_id")),
                }
            )
    packet_list = [packets[key] for key in sorted(packets)]
    (results_dir / "review_packet.json").write_text(
        json.dumps(
            {
                "review_contract": {
                    "contract_version": "reportflow-blind-review-v1",
                    "decisions": ["accept", "reject", "uncertain"],
                    "instruction": "Judge only whether the proposed field and target are supported by the supplied evidence. Do not infer method identity or inspect gold files.",
                    "reviewer_type": "subagent-proxy-not-human",
                    "forbidden_packet_keys": [
                        "method",
                        "source",
                        "strategy",
                        "confidence",
                        "reason",
                        "rationale",
                        "requires_review",
                        "tool_trace",
                        "fallback_used",
                        "model",
                        "provider",
                        "latency",
                        "token_usage",
                        "gold",
                        "expected"
                    ],
                },
                "items": packet_list,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (results_dir / "review_index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return packet_list, index


def _apply_proxy_reviews(
    summaries: list[dict[str, Any]],
    index: dict[str, list[dict[str, str]]],
    reviews_path: Path | None,
) -> None:
    if reviews_path is None or not reviews_path.exists():
        return
    payload = json.loads(reviews_path.read_text(encoding="utf-8"))
    decisions: dict[str, str] = {}
    invalid_review_count = 0
    for item in payload.get("reviews", []):
        checks = item.get("checks", {})
        check_values = [
            checks.get(name)
            for name in (
                "fillable_field",
                "semantic_label",
                "anchor_identity",
                "field_type",
                "replace_mode",
            )
        ]
        if any(value == "fail" for value in check_values):
            derived = "reject"
        elif (
            check_values
            and all(value == "pass" for value in check_values)
            and item.get("evidence_sufficiency") == "sufficient"
        ):
            derived = "accept"
        else:
            derived = "uncertain"
        review_id = item.get("review_id")
        if (
            isinstance(review_id, str)
            and review_id in index
            and item.get("decision") == derived
        ):
            decisions[review_id] = derived
        else:
            invalid_review_count += 1
    by_method = {item["method"]: item for item in summaries}
    routed = {method: 0 for method in by_method}
    reviewed = {method: 0 for method in by_method}
    accepted = {method: 0 for method in by_method}
    rejected = {method: 0 for method in by_method}
    uncertain = {method: 0 for method in by_method}
    for review_id, references in index.items():
        decision = decisions.get(review_id)
        for reference in references:
            method = reference["method"]
            if method not in by_method:
                continue
            routed[method] += 1
            if decision:
                reviewed[method] += 1
            if decision == "accept":
                accepted[method] += 1
            elif decision == "reject":
                rejected[method] += 1
            elif decision == "uncertain":
                uncertain[method] += 1
    for method, summary in by_method.items():
        summary["proxy_review_coverage"] = (
            reviewed[method] / routed[method] if routed[method] else 0.0
        )
        summary["proxy_accept_rate"] = (
            accepted[method] / reviewed[method] if reviewed[method] else 0.0
        )
        summary["proxy_escalation_rate"] = (
            uncertain[method] / reviewed[method] if reviewed[method] else 0.0
        )
        summary["proxy_intervention_rate"] = (
            (rejected[method] + uncertain[method]) / reviewed[method]
            if reviewed[method]
            else 0.0
        )
        summary["proxy_invalid_review_count"] = invalid_review_count
        summary["proxy_reviewer_type"] = "subagent-proxy-not-human"


def score_benchmark(
    root: Path,
    results_dir: Path,
    reviews_path: Path | None = None,
    additional_results_dirs: Iterable[Path] = (),
) -> dict[str, Any]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    for additional_dir in additional_results_dirs:
        rows.extend(_load_jsonl(additional_dir / "raw_results.jsonl"))
    # Current-directory rows intentionally win when a case/method exists in
    # both locations. This allows a new Agent version to reuse frozen baselines
    # without issuing duplicate paid model calls.
    rows.extend(_load_jsonl(results_dir / "raw_results.jsonl"))
    latest = {(row["case_id"], row["method"]): row for row in rows}
    summaries = [
        _score_method(method, manifest["cases"], latest) for method in METHODS
    ]
    packets, review_index = _build_review_files(list(latest.values()), results_dir)
    _apply_proxy_reviews(summaries, review_index, reviews_path)
    report = {
        "dataset_version": manifest["dataset_version"],
        "dataset_kind": manifest["dataset_kind"],
        "case_count": manifest["case_count"],
        "gold_field_count": manifest["gold_field_count"],
        "scored_at": datetime.now(timezone.utc).isoformat(),
        "review_packet_count": len(packets),
        "reviewer_type": "subagent-proxy-not-human",
        "methods": summaries,
        "limitations": manifest["limitations"],
    }
    (results_dir / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    headers = (
        "| Method | Field recall | Anchor accuracy | New-field discovery | "
        "Avg tool calls | Review queue | Fallback |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
    )
    lines = [headers]
    for item in summaries:
        lines.append(
            "| {method} | {field_recall:.1%} | {anchor_accuracy:.1%} | "
            "{new_field_discovery_rate:.1%} | {average_planner_tool_calls:.2f} | "
            "{review_queue_rate:.1%} | {failure_fallback_rate:.1%} |\n".format(**item)
        )
    (results_dir / "summary.md").write_text(
        "# Document Agent Benchmark\n\n"
        "Synthetic controlled benchmark; proxy review is not human annotation.\n\n"
        + "".join(lines),
        encoding="utf-8",
    )
    return report


def _parse_methods(values: list[str]) -> tuple[str, ...]:
    methods = tuple(values)
    unknown = set(methods) - set(METHODS)
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown methods: {sorted(unknown)}")
    return methods


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and run the ReportFlow Document Agent benchmark")
    parser.add_argument(
        "command",
        choices=("generate", "run", "score"),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("benchmarks/document_agent"),
    )
    parser.add_argument(
        "--results-dir",
        type=Path,
        default=Path("benchmarks/document_agent/results/latest"),
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--methods", nargs="+", default=list(METHODS))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--agent-max-steps", type=int, default=4)
    parser.add_argument("--agent-max-tool-calls", type=int, default=3)
    parser.add_argument("--agent-max-run-seconds", type=float, default=60.0)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--additional-results-dir", type=Path, action="append", default=[])
    args = parser.parse_args()
    if args.command == "generate":
        manifest = generate_dataset(args.root)
        print(
            f"BENCHMARK_DATASET_OK cases={manifest['case_count']} "
            f"gold_fields={manifest['gold_field_count']}"
        )
        return
    if args.command == "run":
        methods = _parse_methods(args.methods)
        asyncio.run(
            run_benchmark(
                args.root,
                args.results_dir,
                methods,
                env_file=args.env_file,
                max_steps=args.agent_max_steps,
                max_tool_calls=args.agent_max_tool_calls,
                max_run_seconds=args.agent_max_run_seconds,
                limit=args.limit,
            )
        )
        return
    report = score_benchmark(
        args.root,
        args.results_dir,
        args.reviews,
        args.additional_results_dir,
    )
    print(
        f"BENCHMARK_SCORE_OK cases={report['case_count']} "
        f"review_items={report['review_packet_count']}"
    )


if __name__ == "__main__":
    main()
