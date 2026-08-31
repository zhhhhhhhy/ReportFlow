# Document Agent Benchmark

Synthetic controlled benchmark; proxy review is not human annotation.

| Method | Field recall | Anchor accuracy | New-field discovery | Avg tool calls | Review queue | Fallback |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| rules | 62.5% | 100.0% | 0.0% | 0.00 | 15.0% | 0.0% |
| one_shot_llm | 62.5% | 100.0% | 0.0% | 0.00 | 15.0% | 0.0% |
| document_agent | 82.8% | 100.0% | 54.2% | 2.67 | 35.8% | 8.3% |
