"""API response-time test for thesis section 4.4 (Evaluasi Sistem).

Starts the real FastAPI app (api.py) with Uvicorn on localhost, with the 15-minute
scheduler job disabled, and times GET /assets, /news and /news/{id} in two conditions:

  idle       no AI inference running
  inference  FLAN-T5 + DeBERTa-v3 running in a background thread inside the API
             process, in sequential mode, the way api.py's scheduler runs the pipeline

The background inference loops over the 73 RS articles; its outputs are discarded and
nothing is scraped or written to the database. Usage:
    python benchmark_api_latency.py [--requests 300] [--pause-ms 20]
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INPUTS = ROOT / ("output/flan_evaluation/dual_reference_evaluation/"
                 "run_20261101T153358_903997Z/evaluation_inputs.json")
HOST, PORT = "127.0.0.1", 8765


# ---------------------------------------------------------------- server side
def serve(load: bool, flag_dir: Path) -> None:
    sys.path.insert(0, str(ROOT))
    import uvicorn
    import api
    api.scheduler.add_job = lambda *a, **k: None  # keep the scheduler from scraping/writing

    if load:
        def inference_loop() -> None:
            from main_pipeline import run_ai_inference
            from ai_models.flan_t5 import flan_service
            from ai_models.deberta_classifier import deberta_service
            flan_service.load(); deberta_service.load()
            texts = [r["article_text"] for r in json.loads(INPUTS.read_text(encoding="utf-8"))
                     if r["prompt_condition"] == "short"]
            asyncio.run(run_ai_inference(texts[0], concurrent=False))  # warm-up
            spans = []
            (flag_dir / "ready").write_text("1")
            i = 0
            while not (flag_dir / "stop").exists():
                t0 = time.time()
                asyncio.run(run_ai_inference(texts[i % len(texts)], concurrent=False))
                spans.append((t0, time.time()))
                i += 1
            (flag_dir / "spans.json").write_text(json.dumps(spans))
        threading.Thread(target=inference_loop, daemon=True).start()

    uvicorn.run(api.app, host=HOST, port=PORT, log_level="warning")


# ---------------------------------------------------------------- client side
def stats(values: list[float]) -> dict:
    o = sorted(values)
    return {"n": len(o), "mean": statistics.mean(o), "median": statistics.median(o),
            "p95": o[max(0, round(0.95 * len(o)) - 1)], "min": o[0], "max": o[-1]}


def run_condition(name: str, n: int, pause: float, out: Path) -> tuple[list[dict], dict]:
    import httpx
    flag_dir = out / f"flags_{name}"
    flag_dir.mkdir(parents=True, exist_ok=True)
    args = [sys.executable, str(Path(__file__)), "--serve", "--flag-dir", str(flag_dir)]
    if name == "inference":
        args.append("--load")
    log = (out / f"server_{name}.log").open("w")
    proc = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://{HOST}:{PORT}"
    try:
        with httpx.Client(base_url=base, timeout=30) as client:
            for _ in range(600):  # wait up to 60 s for the server
                try:
                    if client.get("/assets").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("API server did not start; see server log")
            if name == "inference":
                for _ in range(1200):
                    if (flag_dir / "ready").exists():
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("background inference did not start")
            ids = [item["id"] for item in client.get("/news", params={"limit": 100}).json()["items"]]
            endpoints = {"/assets": lambda k: "/assets", "/news": lambda k: "/news",
                         "/news/{id}": lambda k: f"/news/{ids[k % len(ids)]}"}
            for k in range(20):  # warm-up, not recorded
                for f in endpoints.values():
                    client.get(f(k))
            rows, rng = [], random.Random(20261122)
            for k in range(n):
                order = list(endpoints.items())
                rng.shuffle(order)
                for label, f in order:
                    t_wall = time.time(); t0 = time.perf_counter()
                    r = client.get(f(k))
                    body = r.content
                    ms = (time.perf_counter() - t0) * 1e3
                    rows.append({"condition": name, "endpoint": label, "path": f(k),
                                 "status": r.status_code, "bytes": len(body),
                                 "ms": ms, "wall_time": t_wall})
                    time.sleep(pause)
    finally:
        (flag_dir / "stop").write_text("1")
        if name == "inference":
            for _ in range(300):  # let the current inference finish and write its spans
                if (flag_dir / "spans.json").exists():
                    break
                time.sleep(0.1)
        proc.terminate(); proc.wait(timeout=30); log.close()

    extra = {}
    if name == "inference" and (flag_dir / "spans.json").exists():
        spans = json.loads((flag_dir / "spans.json").read_text())
        inside = sum(any(a <= r["wall_time"] <= b for a, b in spans) for r in rows)
        t_start, t_end = rows[0]["wall_time"], rows[-1]["wall_time"]
        extra = {"inference_articles_during_window": sum(1 for a, b in spans if b >= t_start and a <= t_end),
                 "requests_during_active_inference": inside, "requests_total": len(rows)}
    return rows, extra


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--load", action="store_true")
    ap.add_argument("--flag-dir", type=Path)
    ap.add_argument("--requests", type=int, default=300, help="requests per endpoint")
    ap.add_argument("--pause-ms", type=float, default=20.0)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    if a.serve:
        serve(a.load, a.flag_dir)
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = a.out or ROOT / "output/system_evaluation" / f"api_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    all_rows, summary = [], {"requests_per_endpoint": a.requests, "pause_ms": a.pause_ms,
                             "host": f"{HOST}:{PORT}", "conditions": {}}
    for cond in ("idle", "inference"):
        rows, extra = run_condition(cond, a.requests, a.pause_ms / 1000, out)
        all_rows += rows
        bad = sum(r["status"] != 200 for r in rows)
        summary["conditions"][cond] = {
            "non_200": bad, **extra,
            "all_endpoints_ms": stats([r["ms"] for r in rows]),
            "by_endpoint_ms": {e: stats([r["ms"] for r in rows if r["endpoint"] == e])
                               for e in ("/assets", "/news", "/news/{id}")},
        }
        print(cond, json.dumps(summary["conditions"][cond]["all_endpoints_ms"]), extra, flush=True)
    with (out / "per_request.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(all_rows[0])); w.writeheader(); w.writerows(all_rows)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Saved to {out}")


if __name__ == "__main__":
    main()
