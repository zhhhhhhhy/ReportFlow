from __future__ import annotations

import json

from docx import Document

from reportflow.document_agent_benchmark import (
    DATASET_VERSION,
    generate_dataset,
    score_benchmark,
)


def test_benchmark_generator_creates_24_parseable_docx_cases(tmp_path):
    root = tmp_path / "benchmark"
    manifest = generate_dataset(root)

    assert manifest["dataset_version"] == DATASET_VERSION
    assert manifest["dataset_kind"] == "synthetic-controlled"
    assert manifest["case_count"] == 24
    assert manifest["gold_field_count"] >= 120
    assert {item["layout"] for item in manifest["cases"]} == {
        "paragraph",
        "table",
        "multisection",
        "image",
        "dense",
        "mixed",
    }
    assert any(
        not field["rule_recalled"]
        for case in manifest["cases"]
        for field in case["gold_fields"]
    )
    for case in manifest["cases"]:
        path = root / case["docx_path"]
        assert path.exists()
        Document(path)


def test_benchmark_scoring_separates_review_packets_from_gold(tmp_path):
    root = tmp_path / "benchmark"
    results = root / "results" / "latest"
    manifest = generate_dataset(root)
    results.mkdir(parents=True)
    rows = []
    for method in ("rules", "one_shot_llm", "document_agent"):
        for case in manifest["cases"][:1]:
            candidates = []
            for index, gold in enumerate(case["gold_fields"]):
                candidates.append(
                    {
                        "candidate_id": f"{method}-{index}",
                        "suggestion_id": f"s-{index}",
                        "source": "agent" if method == "document_agent" else "rules",
                        "field_key": gold["field_key"],
                        "field_label": gold["field_label"],
                        "field_type": gold["field_type"],
                        "required": False,
                        "replace_mode": "after_label",
                        "target_block_id": gold["target_block_id"],
                        "target_block_uid": gold["target_block_uid"],
                        "confidence": 0.9,
                        "reason": "benchmark fixture",
                        "evidence": [
                            {
                                "block_type": "paragraph",
                                "order_index": 1,
                                "section_title": "",
                                "text": gold["field_label"],
                                "context": {},
                                "is_target": True,
                            }
                        ],
                        "requires_review": index == 0,
                    }
                )
            rows.append(
                {
                    "dataset_version": DATASET_VERSION,
                    "case_id": case["case_id"],
                    "method": method,
                    "status": "completed",
                    "method_fallback": False,
                    "latency_seconds": 0.1,
                    "model_calls": 0,
                    "planner_tool_calls": 0,
                    "trace_consistent": True,
                    "suggestions": [],
                    "agent_run": {"candidates": candidates, "issues": []},
                }
            )
    (results / "raw_results.jsonl").write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows),
        encoding="utf-8",
    )

    report = score_benchmark(root, results)

    assert report["review_packet_count"] == 1
    packet_text = (results / "review_packet.json").read_text(encoding="utf-8")
    packet = json.loads(packet_text)
    assert "rule_recalled" not in packet_text
    assert all("confidence" not in item for item in packet["items"])
    assert all("reason" not in item for item in packet["items"])
    assert all("target" in item for item in packet["items"])
    assert "subagent-proxy-not-human" in packet_text
    assert all(item["field_recall"] == 1.0 for item in report["methods"])

    review_id = packet["items"][0]["review_id"]
    reviews = results / "proxy_reviews.json"
    reviews.write_text(
        json.dumps(
            {
                "contract_version": "reportflow-blind-review-v1",
                "reviewer": {
                    "kind": "ai_subagent_proxy",
                    "gold_access": False,
                    "method_access": False,
                },
                "reviews": [
                    {
                        "review_id": review_id,
                        "checks": {
                            "fillable_field": "pass",
                            "semantic_label": "pass",
                            "anchor_identity": "pass",
                            "field_type": "pass",
                            "replace_mode": "pass",
                        },
                        "evidence_sufficiency": "sufficient",
                        "decision": "accept",
                        "reason_codes": [],
                        "supporting_block_uids": [],
                        "notes": "",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    reviewed_report = score_benchmark(root, results, reviews)
    assert all(
        item["proxy_review_coverage"] == 1.0
        and item["proxy_accept_rate"] == 1.0
        and item["proxy_invalid_review_count"] == 0
        for item in reviewed_report["methods"]
    )
