# API response-time test — thesis section 4.4 (Evaluasi Sistem)

Run: 22 November 2026, about 02:39 WIB (`api_20261121T193907Z`, UTC).
Script: `benchmark_api_latency.py` (branch `eval/flan-t5`). Device: MacBook Pro M5, 24 GB, on AC power,
same as the component benchmark in `../run_20261121T181311Z/`.

## Setup
- Real FastAPI app (`api.py`) served by Uvicorn 0.52.4 on 127.0.0.1:8765; FastAPI 0.141.1,
  Starlette 1.6.0, Pydantic 2.13.5 (versions pinned in `requirements.txt`).
- The 15-minute scheduler job was disabled for the test; nothing was scraped.
- Database: `crypto_news_db` with 72 unique articles loaded by `load_rs_articles_to_db.py`
  (the 73 RS articles through the main pipeline steps; 1 dropped by the top-10 filter).
  Load log: `../db_load_rs73.json`.
- Endpoints: `GET /assets`, `GET /news` (default page, 20 items, 11,011 bytes),
  `GET /news/{id}` (cycling through article IDs).
- 300 requests per endpoint per condition (900 per condition), random endpoint order,
  20 ms pause between requests, keep-alive HTTP client, 20 warm-up rounds not recorded.

## Conditions
- **idle**: no AI inference running.
- **inference**: FLAN-T5 and DeBERTa-v3 running continuously in a background thread inside the
  API process, sequential mode, as `api.py`'s scheduler runs the pipeline. All 900 requests were
  sent while an article was being processed (8 articles during the window; see
  `flags_inference/spans.json`).

## Results (ms)
| Endpoint | Idle mean | Idle median | Idle p95 | Inference mean | Inference median | Inference p95 |
|---|---:|---:|---:|---:|---:|---:|
| /assets | 14.88 | 14.75 | 18.69 | 7.88 | 7.70 | 9.81 |
| /news | 10.18 | 10.23 | 12.10 | 6.37 | 6.11 | 7.77 |
| /news/{id} | 5.23 | 5.28 | 6.64 | 2.83 | 2.72 | 4.07 |
| All | 10.10 | 10.21 | 17.27 | 5.69 | 6.06 | 8.92 |

- All 1,800 responses returned HTTP 200.
- Above 35 ms: 0 idle, 1 during inference (66.39 ms on /news, a single outlier).
- Responses were faster during inference than idle. The test does not identify the cause; a likely
  one is CPU power management (the processor stays at higher clock speeds while busy).

## Database schema note
`/news/{id}` returns HTTP 500 on this machine's database because `news_articles.target_investor`
is `varchar(50)` while `TABLE_DDL.sql` and `database.py` define it as JSONB (commit `5908e7e`).
For this test only, the column was converted to JSONB and then restored to `varchar(50)`;
the 72 values were verified identical to a snapshot taken before the change.
