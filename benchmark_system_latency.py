"""System latency benchmark for thesis section 4.4 (Evaluasi Sistem).

Runs the production components from main (final FLAN-T5 config 3072/192) on the
same 73 RS articles used in the FLAN evaluation (4.2.3), on this machine.

Phases
  1. Load: model load time per component (cold start, reported separately).
  2. Components: per-article latency of regex NER, MiniLM embedding, the pgvector
     duplicate query (read-only), FLAN-T5 and DeBERTa-v3, each timed alone.
  3. Pipeline: main_pipeline.run_ai_inference in sequential and concurrent mode,
     in ABBA order (S, C, C, S) to balance warm-up and thermal drift.

Nothing is scraped and nothing is written to the database. Usage:
    python benchmark_system_latency.py [--limit N] [--out DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import platform
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
INPUTS = ROOT / ("output/flan_evaluation/dual_reference_evaluation/"
                 "run_20261101T153358_903997Z/evaluation_inputs.json")
MODES_ORDER = ("sequential", "concurrent", "concurrent", "sequential")


def load_articles(limit: int | None) -> list[dict]:
    rows = [r for r in json.loads(INPUTS.read_text(encoding="utf-8"))
            if r["prompt_condition"] == "short"]
    rows.sort(key=lambda r: int(r["source_index"]))
    for r in rows:
        if not r["article_text"].startswith(r["title"] + ". "):
            raise ValueError(f"article {r['source_index']} is not 'title. body'")
    return rows[:limit] if limit else rows


def stats(values: list[float]) -> dict:
    ordered = sorted(values)
    p95 = ordered[max(0, round(0.95 * len(ordered)) - 1)]
    return {"n": len(values), "mean": statistics.mean(values),
            "median": statistics.median(values), "min": ordered[0],
            "max": ordered[-1], "p95_nearest_rank": p95, "total": sum(values)}


def shell(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as exc:  # noqa: BLE001 - environment info is best-effort
        return f"unavailable: {exc}"


def environment() -> dict:
    import torch, transformers, sentence_transformers  # noqa: E401
    hw = shell(["system_profiler", "SPHardwareDataType"])
    pick = lambda key: next((l.split(":", 1)[1].strip() for l in hw.splitlines()  # noqa: E731
                             if l.strip().startswith(key)), None)
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "model_name": pick("Model Name"), "chip": pick("Chip"),
        "cores": pick("Total Number of Cores"), "memory": pick("Memory"),
        "macos": platform.mac_ver()[0], "python": platform.python_version(),
        "torch": torch.__version__, "transformers": transformers.__version__,
        "sentence_transformers": sentence_transformers.__version__,
        "mps_available": torch.backends.mps.is_available(),
        "power_source": shell(["pmset", "-g", "batt"]).splitlines()[0:1],
        "git_commit": shell(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
    }


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    articles = load_articles(args.limit)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = args.out or ROOT / "output/system_evaluation" / f"run_{stamp}"
    out.mkdir(parents=True, exist_ok=True)

    # ---- Phase 1: load (cold start) ----
    load = {}
    t = perf_counter()
    from ai_models.novelty_detection import embedding_model  # loads MiniLM on import
    load["all-MiniLM-L6-v2"] = perf_counter() - t
    t = perf_counter()
    from ai_models.crypto_ner import extract_and_link_entities
    load["regex_ner_import"] = perf_counter() - t
    from ai_models.flan_t5 import flan_service, DEFAULT_MAX_INPUT_TOKENS, DEFAULT_MAX_NEW_TOKENS
    from ai_models.deberta_classifier import deberta_service
    t = perf_counter(); flan_service.load(); load["FLAN-T5"] = perf_counter() - t
    t = perf_counter(); deberta_service.load(); load["DeBERTa-v3"] = perf_counter() - t
    from database import SessionLocal, NewsArticle
    from sqlalchemy import select
    from main_pipeline import run_ai_inference

    env = environment()
    env.update(flan_device=flan_service.device, deberta_device=deberta_service.device,
               minilm_device=str(embedding_model.device),
               flan_max_input_tokens=DEFAULT_MAX_INPUT_TOKENS,
               flan_max_new_tokens=DEFAULT_MAX_NEW_TOKENS, articles=len(articles),
               inputs=str(INPUTS.relative_to(ROOT)))
    print(json.dumps(env, indent=2), flush=True)

    db = SessionLocal()

    def pg_query(vector: list[float]) -> float:
        q = select(NewsArticle.id).where(
            NewsArticle.embedding.cosine_distance(vector) < 0.2).limit(1)
        t0 = perf_counter(); db.execute(q).scalar_one_or_none(); return perf_counter() - t0

    # First-call latency on the first article (warm-up, reported separately).
    first = articles[0]["article_text"]
    cold = {}
    t = perf_counter(); extract_and_link_entities(first); cold["regex_ner"] = perf_counter() - t
    t = perf_counter(); vec = embedding_model.encode(first).tolist(); cold["minilm"] = perf_counter() - t
    cold["pgvector_query"] = pg_query(vec)
    t = perf_counter(); flan_service.summarize_with_metrics(first); cold["flan"] = perf_counter() - t
    t = perf_counter(); deberta_service.classify(first); cold["deberta"] = perf_counter() - t

    # ---- Phase 2: components, each timed alone ----
    comp_rows = []
    for i, a in enumerate(articles, 1):
        text = a["article_text"]
        t = perf_counter(); ents = extract_and_link_entities(text); ner = perf_counter() - t
        t = perf_counter(); vec = embedding_model.encode(text).tolist(); emb = perf_counter() - t
        pgq = pg_query(vec)
        t = perf_counter(); fr = flan_service.summarize_with_metrics(text); flan = perf_counter() - t
        t = perf_counter(); dr = deberta_service.classify(text); deb = perf_counter() - t
        comp_rows.append({
            "source_index": a["source_index"], "chars": len(text),
            "regex_ner_ms": ner * 1e3, "minilm_ms": emb * 1e3, "pgvector_query_ms": pgq * 1e3,
            "flan_s": flan, "flan_generate_s": fr.inference_seconds,
            "flan_input_tokens": fr.input_token_count, "flan_output_tokens": fr.output_token_count,
            "flan_truncated": fr.input_was_truncated,
            "deberta_s": deb, "deberta_inference_s": dr.inference_seconds,
            "entities": len(ents), "summary": fr.summary,
        })
        print(f"[components {i}/{len(articles)}] flan={flan:.2f}s deberta={deb:.2f}s "
              f"minilm={emb*1e3:.1f}ms ner={ner*1e3:.2f}ms", flush=True)
    write_csv(out / "per_article_components.csv", comp_rows)

    # ---- Phase 3: pipeline modes, ABBA ----
    pipe_rows, runs = [], []
    for run_no, mode in enumerate(MODES_ORDER, 1):
        t_run = perf_counter()
        for i, a in enumerate(articles, 1):
            text = a["article_text"]
            t = perf_counter()
            vec = embedding_model.encode(text).tolist()
            pg_query(vec)
            pre = perf_counter() - t
            outcome = await run_ai_inference(text, concurrent=(mode == "concurrent"))
            pipe_rows.append({
                "run": run_no, "mode": mode, "source_index": a["source_index"],
                "novelty_s": pre, "inference_s": outcome.elapsed_seconds,
                "article_s": pre + outcome.elapsed_seconds,
                "errors": ";".join(f"{k}:{v}" for k, v in outcome.errors.items()),
                "summary": outcome.summary_result.summary if outcome.summary_result else "",
                "category": outcome.classification_result.category if outcome.classification_result else "",
            })
        wall = perf_counter() - t_run
        runs.append({"run": run_no, "mode": mode, "wall_s": wall,
                     "throughput_per_min": len(articles) / wall * 60})
        print(f"[pipeline run {run_no}] {mode}: {wall:.1f}s", flush=True)
    write_csv(out / "pipeline_runs_per_article.csv", pipe_rows)
    db.close()

    # ---- Summary ----
    col = lambda rows, k: [r[k] for r in rows]  # noqa: E731
    summary = {
        "load_seconds": load, "first_call_seconds": cold,
        "components": {
            "regex_ner_ms": stats(col(comp_rows, "regex_ner_ms")),
            "minilm_ms": stats(col(comp_rows, "minilm_ms")),
            "pgvector_query_ms": stats(col(comp_rows, "pgvector_query_ms")),
            "flan_s": stats(col(comp_rows, "flan_s")),
            "deberta_s": stats(col(comp_rows, "deberta_s")),
            "flan_output_tokens": stats(col(comp_rows, "flan_output_tokens")),
            "flan_truncated": sum(bool(r["flan_truncated"]) for r in comp_rows),
        },
        "pipeline_runs": runs, "pipeline": {},
    }
    for mode in ("sequential", "concurrent"):
        rows = [r for r in pipe_rows if r["mode"] == mode]
        mruns = [r for r in runs if r["mode"] == mode]
        summary["pipeline"][mode] = {
            "inference_s": stats(col(rows, "inference_s")),
            "article_s": stats(col(rows, "article_s")),
            "wall_s_per_run": [r["wall_s"] for r in mruns],
            "wall_s_mean": statistics.mean(r["wall_s"] for r in mruns),
            "throughput_per_min_mean": statistics.mean(r["throughput_per_min"] for r in mruns),
            "errors": sum(bool(r["errors"]) for r in rows),
        }
    by_mode = {}
    for r in pipe_rows:
        by_mode.setdefault((r["source_index"]), {}).setdefault(r["mode"], set()).add(r["summary"])
    summary["summaries_identical_across_modes_and_runs"] = sum(
        len(v["sequential"] | v["concurrent"]) == 1 for v in by_mode.values())
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out / "environment.json").write_text(json.dumps(env, indent=2), encoding="utf-8")
    print(json.dumps(summary["pipeline"], indent=2))
    print(f"\nSaved to {out}")


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    asyncio.run(main())
