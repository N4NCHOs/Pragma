# System latency benchmark — thesis section 4.4 (Evaluasi Sistem)

Run: 22 November 2026, 01:13–01:33 WIB (`run_20261121T181311Z`, UTC).
Script: `benchmark_system_latency.py` (repo root, branch `eval/flan-t5`, commit `fe4f67f` + script).

## Setup
- Device: MacBook Pro, Apple M5, 10 cores (4 Super + 6 Efficiency), 24 GB unified memory, on AC power.
- Software: macOS 27.0.1, Python 3.12.10, PyTorch 2.13.0 (MPS), Transformers 5.14.1, Sentence-Transformers 5.6.0.
- All three neural models ran on the M5 GPU (MPS): FLAN-T5, DeBERTa-v3, all-MiniLM-L6-v2.
- FLAN-T5: final configuration (short prompt, 3,072 input tokens, `max_new_tokens=192`, 4 beams).
- Input: the same 73 RS articles as the FLAN evaluation (4.2.3), formatted as the pipeline does
  (`title + ". " + full_body`), from `output/flan_evaluation/dual_reference_evaluation/run_20261101T153358_903997Z/evaluation_inputs.json`.
- No scraping; nothing written to PostgreSQL. The pgvector query is read-only against the live `crypto_db`.

## Method
1. Model load and first call (cold start) measured separately.
2. Each component timed alone on all 73 articles (`per_article_components.csv`).
3. `main_pipeline.run_ai_inference` run over all 73 articles in ABBA order:
   sequential, concurrent, concurrent, sequential (`pipeline_runs_per_article.csv`).

## Results — per component (73 articles, after warm-up)
| Component | Mean | Median | Min | Max | Total |
|---|---:|---:|---:|---:|---:|
| Dictionary-Based Regex | 0.145 ms | 0.119 ms | 0.058 ms | 0.382 ms | 0.011 s |
| all-MiniLM-L6-v2 (embedding) | 8.03 ms | 7.54 ms | 6.32 ms | 14.47 ms | 0.59 s |
| pgvector query (cosine, read-only) | 1.91 ms | 1.57 ms | 0.87 ms | 6.87 ms | 0.14 s |
| DeBERTa-v3 | 1.613 s | 1.580 s | 1.014 s | 2.866 s | 117.73 s |
| FLAN-T5 | 1.896 s | 1.662 s | 0.652 s | 6.142 s | 138.40 s |

- First call (cold start): FLAN-T5 1.63 s, DeBERTa-v3 1.71 s, MiniLM 0.18 s.
- Model load: MiniLM 3.69 s, FLAN-T5 0.84 s, DeBERTa-v3 0.62 s.
- FLAN-T5 maximum: article #37 (1,910 input tokens, 140 output tokens). FLAN time correlates with
  input tokens (r = 0.66) and output tokens (r = 0.63). No FLAN input was truncated.

## Results — pipeline mode
| Measure | Sequential | Concurrent | Difference |
|---|---:|---:|---|
| Mean inference time per article | 3.225 s | 3.287 s | concurrent +1.9% |
| Total time, 73 articles (mean of 2 runs) | 236.08 s | 240.70 s | concurrent +4.62 s |
| Throughput | 18.55 articles/min | 18.20 articles/min | concurrent −1.9% |
| Errors | 0 | 0 | |

- Runs: S 236.61 s, C 240.48 s, C 240.92 s, S 235.55 s.
- All 73 summaries were identical across the four runs (deterministic decoding).
- On a single M5 GPU, FLAN-T5 and DeBERTa-v3 contend for the same device, so running them in
  parallel threads does not shorten inference. Concurrency still moves inference off the event loop.

## Context
- Duplicate early exit: MiniLM + pgvector ≈ 9.9 ms, versus ≈ 3.2 s for full inference of a unique article.
- With RSS_LIMIT = 3 and a 15-minute schedule, one cycle needs at most ~10 s of inference.

## Not measured
API response time of `/news` and `/assets` (skipped by decision on 22 November 2026).
