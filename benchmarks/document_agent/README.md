# ReportFlow Document Agent Benchmark

This benchmark compares three bounded methods over the same parsed DOCX snapshots:

1. deterministic rules;
2. one-shot OpenAI-compatible metadata refinement;
3. the multi-step Document Agent with read-only tools.

`generate` creates 24 controlled DOCX templates across paragraph, table, multi-section,
image, dense-inline, and mixed layouts. Each case contains both rule-visible fields and
parser-visible semantic fields intentionally absent from the deterministic hint list.
The generated manifest binds every gold field to an exact `block_id / block_uid`.

The dataset is synthetic and contains no customer data. It is suitable for mechanism
testing and regression, but it is not evidence of performance on real business files.
Add anonymized real templates as a separately versioned dataset instead of relabeling
these fixtures as real.

## Run

```bash
.venv/bin/python scripts/document_agent_benchmark.py generate
.venv/bin/python scripts/document_agent_benchmark.py run --methods rules one_shot_llm document_agent
.venv/bin/python scripts/document_agent_benchmark.py score
```

Runs append one checkpointed JSON row per case and method. Re-running skips completed
pairs. Results never contain API keys. The LLM methods send synthetic document text to
the configured endpoint; do not point the command at real templates without a separate
data review.

`score` produces strict field-label recall, anchor accuracy, new-field discovery,
planner tool-call average, review-queue rate, fallback rate, precision, model-call
count, and latency. Planner tool calls count calls that reached the read-only toolbox,
exclude deterministic evidence collection by the verifier, and are reported separately
from attempted calls rejected at a budget boundary.

It also writes `review_packet.json`, which deliberately omits method identity and gold
answers. A reviewer returns `accept`, `reject`, or `uncertain` for each `review_id`.
When a subagent performs this work, the result must remain labelled
`subagent-proxy-not-human`; it is not a substitute for real human annotation.

The frozen 2026-08-24 protocol, v1-v3 results, failure analysis, and reviewer
disagreement are recorded in `EXPERIMENT_REPORT_2026-08-24.md`.
