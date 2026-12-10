"""Бенчмарк API: TTFT і end-to-end через SSE, p50/p99, розклад затримки за етапами trace, токени і вартість.
Запуск: API щойно перезапущено (перший запит = холодний: завантаження індексу/моделей embedding і rerank).
  python scripts/bench.py --api http://localhost:8000 --key KEY --label optimized --runs 3
Кеш вимкнено (use_cache=false), щоб міряти саму систему. Запити послідовні (free tier ≈ 10 RPM)."""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path

import httpx
import yaml


def pct(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


async def one(c: httpx.AsyncClient, q: str) -> dict:
    t0 = time.perf_counter()
    ttft, done, err = None, None, None
    async with c.stream("POST", "/v1/ask/stream", json={"question": q, "use_cache": False}) as r:
        if r.status_code != 200:
            body = (await r.aread()).decode()[:200]
            return {"question": q, "status": r.status_code, "error": body, "e2e_ms": (time.perf_counter() - t0) * 1000}
        ev = None
        async for line in r.aiter_lines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                if ev == "token" and ttft is None:
                    ttft = (time.perf_counter() - t0) * 1000
                elif ev == "done":
                    done = json.loads(line[5:])
                elif ev == "error":
                    err = json.loads(line[5:])
    e2e = (time.perf_counter() - t0) * 1000
    if err or not done:
        return {"question": q, "status": (err or {}).get("status", 0), "error": err, "e2e_ms": e2e}
    return {"question": q, "status": 200, "ttft_ms": ttft, "e2e_ms": e2e, "stages_ms": done["stages_ms"],
            "usage": done["usage"], "models": done["models"], "fallback": done["fallback"], "trace_id": done["trace_id"],
            "stop_reason": done["stop_reason"], "answer_chars": len(done["answer"])}


def summarize(rows: list[dict], prices: dict) -> dict:
    ok = [r for r in rows if r["status"] == 200]
    stages = sorted({k for r in ok for k in r["stages_ms"]})
    s = {"n": len(rows), "ok": len(ok), "errors": len(rows) - len(ok),
         "ttft_ms": {"p50": pct([r["ttft_ms"] for r in ok], 50), "p99": pct([r["ttft_ms"] for r in ok], 99)},
         "e2e_ms": {"p50": pct([r["e2e_ms"] for r in ok], 50), "p99": pct([r["e2e_ms"] for r in ok], 99)},
         "stages_ms": {k: {"p50": pct([r["stages_ms"].get(k, 0) for r in ok], 50),
                           "p99": pct([r["stages_ms"].get(k, 0) for r in ok], 99),
                           "mean": round(statistics.mean(r["stages_ms"].get(k, 0) for r in ok), 1)} for k in stages}}
    if ok:
        s["other_ms_mean"] = round(statistics.mean(r["e2e_ms"] - sum(v for k, v in r["stages_ms"].items()
                                                                     if not k.startswith("search:")) for r in ok), 1)
        tin = statistics.mean(r["usage"]["tokens_in"] for r in ok)
        tout = statistics.mean(r["usage"]["tokens_out"] for r in ok)
        cost = statistics.mean(r["usage"]["cost_usd"] for r in ok)
        s["per_request"] = {"tokens_in": round(tin), "tokens_out": round(tout), "steps": round(statistics.mean(
            r["usage"]["steps"] for r in ok), 2), "cost_usd": round(cost, 6)}
        s["per_1000_requests_usd"] = {"llm": round(cost * 1000, 3), "embeddings_query": 0.0, "rerank": 0.0, "judge": 0.0,
                                      "total": round(cost * 1000, 3)}
        s["fallback_share"] = round(sum(r["fallback"] for r in ok) / len(ok), 3)
    return s


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--questions", default="bench/questions.txt")
    ap.add_argument("--out", default="bench/results")
    a = ap.parse_args()
    qs = [l.strip() for l in Path(a.questions).read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    assert len(set(qs)) >= 20, f"потрібно ≥20 різних питань, є {len(set(qs))}"
    g = yaml.safe_load(Path("gateway.yaml").read_text(encoding="utf-8"))
    async with httpx.AsyncClient(base_url=a.api, headers={"X-API-Key": a.key}, timeout=300) as c:
        cold = await one(c, "Холодний запит: що таке аварія рівня Major?")
        print(f"cold: status={cold['status']} ttft={cold.get('ttft_ms')} e2e={cold['e2e_ms']:.0f} ms")
        rows = []
        for run in range(1, a.runs + 1):
            for i, q in enumerate(qs, 1):
                r = await one(c, q)
                r["run"] = run
                rows.append(r)
                print(f"run{run} {i:02d}/{len(qs)} {r['status']} ttft={r.get('ttft_ms') or 0:.0f} e2e={r['e2e_ms']:.0f} "
                      f"tok={r.get('usage', {}).get('tokens_in', '-')}/{r.get('usage', {}).get('tokens_out', '-')}")
    res = {"label": a.label, "date": time.strftime("%Y-%m-%d %H:%M"), "runs": a.runs, "questions": len(qs),
           "pricing_checked": g.get("pricing_checked"), "pricing": g["pricing_usd_per_1m"], "models": [m["name"] for m in g["models"]],
           "cold": cold, "summary": summarize(rows, g["pricing_usd_per_1m"]), "rows": rows}
    Path(a.out).mkdir(parents=True, exist_ok=True)
    p = Path(a.out) / f"{a.label}.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res["summary"], ensure_ascii=False, indent=1))
    print("saved", p)


if __name__ == "__main__":
    asyncio.run(main())
