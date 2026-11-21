"""Load the 73 RS evaluation articles into crypto_news_db through the main pipeline steps.

Skips only the live scraper. Every other step is the same as main_pipeline.run_pipeline:
top-10 asset filter -> MiniLM novelty check against the database -> NER, FLAN-T5 and
DeBERTa-v3 (sequential mode, as the API scheduler runs it) for unique articles ->
save the row. Used to give the API latency test (thesis 4.4) realistic data.

Refuses to run if any of the 73 URLs is already in the database, so it cannot insert
the same articles twice. Usage:
    python load_rs_articles_to_db.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / ("output/flan_evaluation/rs_output_lengths/"
                 "run_20261101T125023_557980Z/selected_articles.json")
OUT = ROOT / "output/system_evaluation/db_load_rs73.json"


def clean(value):
    return None if value in (None, "", "None") else value


async def main() -> None:
    sys.path.insert(0, str(ROOT))
    from database import SessionLocal, NewsArticle
    from ai_models.filters import is_top_10_news
    from ai_models.novelty_detection import process_incoming_news
    from main_pipeline import run_ai_inference

    rows = json.loads(SOURCE.read_text(encoding="utf-8"))
    rows.sort(key=lambda r: int(r["source_index"]))
    articles = [{
        "title": r["title"], "full_body": r["full_body"], "rss_summary": clean(r.get("rss_summary")),
        "url": r["url"], "image_url": clean(r.get("image_url")), "source_index": r["source_index"],
    } for r in rows]

    db = SessionLocal()
    existing = db.query(NewsArticle.url).filter(
        NewsArticle.url.in_([a["url"] for a in articles])).count()
    if existing:
        db.close()
        sys.exit(f"Refusing to load: {existing} of these URLs are already in the database.")

    log, started = [], perf_counter()
    try:
        for i, article in enumerate(articles, 1):
            entry = {"source_index": article["source_index"], "title": article["title"]}
            if not is_top_10_news(article):
                entry["status"] = "dropped_not_top10"
                log.append(entry)
                print(f"[{i}/73] DROPPED (not top-10): {article['title'][:60]}")
                continue
            row = process_incoming_news(article, db)
            if row.is_redundant is False:
                full_text = f"{article['title']}. {article['full_body']}"
                outcome = await run_ai_inference(full_text, concurrent=False)
                if outcome.errors:
                    entry["errors"] = {k: str(v) for k, v in outcome.errors.items()}
                row.extracted_assets = outcome.entities
                if outcome.summary_result is not None:
                    row.summary = outcome.summary_result.summary
                if outcome.classification_result is not None:
                    c = outcome.classification_result
                    row.category, row.impact = c.category, c.impact
                    row.sentiment, row.target_investor = c.sentiment, c.target_investor
                entry["inference_s"] = outcome.elapsed_seconds
            db.add(row)
            db.commit()
            db.refresh(row)
            entry.update(status="redundant" if row.is_redundant else "unique", db_id=row.id)
            log.append(entry)
            print(f"[{i}/73] id={row.id} {entry['status']} {article['title'][:60]}", flush=True)
    finally:
        db.close()

    summary = {
        "source": str(SOURCE.relative_to(ROOT)), "seconds": perf_counter() - started,
        "unique": sum(e["status"] == "unique" for e in log),
        "redundant": sum(e["status"] == "redundant" for e in log),
        "dropped": sum(e["status"].startswith("dropped") for e in log),
        "errors": sum("errors" in e for e in log), "articles": log,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print({k: v for k, v in summary.items() if k != "articles"})


if __name__ == "__main__":
    asyncio.run(main())
