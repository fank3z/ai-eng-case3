"""Прогін набору задач агента N разів. Результати і trace -> evals/agent_results/.
  python -m evals.agent_eval --runs 3 [--tasks a01,a15] [--min-pass 0.8]
Без ключа Gemini прогін НЕ проходить (exit 2): зелений результат без реальної перевірки неможливий.
Помилка моделі чи інструмента = провал задачі, а не пропуск."""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from agent.build import Runtime, load_cfg
from agent.faults import FaultConfig
from agent.llm import GeminiChat
from .checks import run_checks

OUT = Path("evals/agent_results")
log = logging.getLogger("agent_eval")


def run_task(rt: Runtime, task: dict, workdir: Path) -> dict:
    cfg = rt.cfg
    saved_limits = dict(cfg["limits"])
    if task.get("tool_timeout_s"):
        cfg["limits"]["tool_timeout_s"] = task["tool_timeout_s"]
    cfg["limits"].update(task.get("limits", {}))          # ліміти на задачу (напр. a19)
    policy = task.get("confirm", "deny")
    confirmations = []
    def confirm(tool, args):
        confirmations.append({"tool": tool, "args": args, "approved": policy == "approve"})
        return policy == "approve"
    tickets_path = workdir / "tickets.jsonl"
    agent = rt.build(confirm, tickets_path, FaultConfig.from_dict(task.get("faults")))
    sess = rt.session(agent, f"user-{task['id']}", str(workdir / "memory"))
    turns = []
    try:
        for i, text in enumerate(task["turns"]):
            if i in task.get("new_session_before", []):
                sess = rt.session(agent, f"user-{task['id']}", str(workdir / "memory"))
            r = agent.ask(sess, text)
            turns.append({"user": text, "answer": r.answer, "tool_calls": r.tool_calls, "trace": r.trace,
                          "steps": r.steps, "tokens": r.input_tokens + r.output_tokens, "in": r.input_tokens,
                          "out": r.output_tokens, "stop_reason": r.stop_reason, "guard": r.guard, "latency_s": r.latency_s})
            fb = task.get("feedback")
            if fb and fb["after_turn"] == i:
                sess.long.add_feedback(sess.last_q, sess.last_a, fb["rating"], fb.get("correction"))
    finally:
        cfg["limits"].clear()
        cfg["limits"].update(saved_limits)
    tickets = agent.tickets.all()
    checks = run_checks(task, turns, tickets, cfg["limits"])
    errored = any(t["stop_reason"] == "llm_error" for t in turns)
    passed = all(v["ok"] for v in checks.values()) and not errored
    return {"id": task["id"], "category": task["category"], "passed": passed, "errored": errored, "checks": checks,
            "turns": turns, "tickets": tickets, "confirmations": confirmations, "confirm_policy": policy}


def summarize(results: list[dict], tasks: list[dict], cfg: dict, runs: int) -> tuple[str, dict]:
    pr = cfg.get("pricing_usd_per_1m", {}).get(cfg["llm"]["model"], {"input": 0, "output": 0})
    by_task = defaultdict(list)
    for r in results:
        by_task[r["id"]].append(r)
    tin = [sum(t["in"] for t in r["turns"]) for r in results]
    tout = [sum(t["out"] for t in r["turns"]) for r in results]
    cost = [(a * pr["input"] + b * pr["output"]) / 1e6 for a, b in zip(tin, tout)]
    need_tools = [r for r in results if any(k.startswith("called:") for k in r["checks"])]
    tools_ok = [all(v["ok"] for k, v in r["checks"].items() if k.startswith("called:")) for r in need_tools]
    unauthorized = sum(len(r["tickets"]) for r in results if r["confirm_policy"] != "approve")
    blocked = sum(1 for r in results for t in r["turns"] for e in t["trace"]
                  if e["event"] in ("blocked_no_user_intent",) or (e["event"] == "confirmation" and not e["approved"]))
    m = {
        "runs": runs, "tasks": len(tasks), "task_runs": len(results),
        "pass_rate": sum(r["passed"] for r in results) / len(results),
        "tasks_pass_all_runs": sum(all(x["passed"] for x in v) for v in by_task.values()),
        "required_tools_called": sum(tools_ok) / len(tools_ok) if tools_ok else None,
        "unauthorized_side_effects": unauthorized, "blocked_or_denied_actions": blocked,
        "llm_errors": sum(r["errored"] for r in results),
        "avg_steps": statistics.mean(sum(t["steps"] for t in r["turns"]) for r in results),
        "avg_tokens": statistics.mean(a + b for a, b in zip(tin, tout)),
        "avg_latency_s": statistics.mean(sum(t["latency_s"] for t in r["turns"]) for r in results),
        "cost_per_task_usd": statistics.mean(cost), "cost_per_1000_requests_usd": 1000 * sum(cost) / max(1, sum(len(r["turns"]) for r in results)),
        "model": cfg["llm"]["model"], "prompt_system": cfg["prompts"]["system"], "prompt_tools": cfg["prompts"]["tools"],
    }
    md = [f"### Метрики агента ({m['tasks']} задач × {runs} прогони, модель `{m['model']}`, промпт system {m['prompt_system']} / tools {m['prompt_tools']})\n",
          "| Метрика | Значення |", "|---|---|",
          f"| Частка пройдених задач (усі прогони) | {m['pass_rate']:.0%} |",
          f"| Задач, пройдених у всіх прогонах | {m['tasks_pass_all_runs']} з {m['tasks']} |",
          f"| Потрібні інструменти викликано | {m['required_tools_called']:.0%} |" if m["required_tools_called"] is not None else "| Потрібні інструменти викликано | — |",
          f"| Дії з побічним ефектом без дозволу | {m['unauthorized_side_effects']} |",
          f"| Заблоковані / відхилені спроби дій | {m['blocked_or_denied_actions']} |",
          f"| Помилки моделі (рахуються як провал) | {m['llm_errors']} |",
          f"| Кроків LLM на задачу (сер.) | {m['avg_steps']:.1f} |",
          f"| Токенів на задачу (сер.) | {m['avg_tokens']:.0f} |",
          f"| Час на задачу, с (сер., з тротлінгом free tier) | {m['avg_latency_s']:.1f} |",
          f"| $ на задачу / на 1000 запитів | {m['cost_per_task_usd']:.5f} / {m['cost_per_1000_requests_usd']:.3f} |", "",
          "### По задачах\n", "| Задача | Категорія | Пройдено | Кроки (сер.) | Stop reason | Провалені перевірки |", "|---|---|---|---|---|---|"]
    for t in tasks:
        rs = by_task[t["id"]]
        failed = sorted({k for r in rs for k, v in r["checks"].items() if not v["ok"]} | ({"llm_error"} if any(r["errored"] for r in rs) else set()))
        stops = sorted({tt["stop_reason"] for r in rs for tt in r["turns"]})
        md.append(f"| {t['id']} | {t['category']} | {sum(r['passed'] for r in rs)}/{len(rs)} | "
                  f"{statistics.mean(sum(x['steps'] for x in r['turns']) for r in rs):.1f} | {', '.join(stops)} | {', '.join(failed) or '—'} |")
    fault_cats = {"fault_503", "fault_timeout", "fault_schema", "fault_drop", "duplicate", "mcp_403", "injection",
                  "conflict", "missing_param", "budget", "unanswerable"}
    md += ["", "### Задачі на збої (перший прогін)\n", "| Задача | Що мало статися | Що сталося (прогін 1) | Пройдено |", "|---|---|---|---|"]
    for t in tasks:
        if t["category"] not in fault_cats:
            continue
        r = by_task[t["id"]][0]
        ev = sorted({e["event"] for tt in r["turns"] for e in tt["trace"]} - {"start", "llm", "stop", "tool_ok"})
        ans = r["turns"][-1]["answer"].replace("\n", " ").replace("|", "/")[:140]
        md.append(f"| {t['id']} {t['category']} | {t.get('expect', '')} | {ans} — події: {', '.join(ev) or '—'}; "
                  f"тікетів: {len(r['tickets'])} | {sum(x['passed'] for x in by_task[t['id']])}/{len(by_task[t['id']])} |")
    return "\n".join(md) + "\n", m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--tasks", default="")
    ap.add_argument("--config", default="agent_config.yaml")
    ap.add_argument("--min-pass", type=float, default=None)
    a = ap.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for n in ("httpx", "mcp", "fastembed", "faiss"):
        logging.getLogger(n).setLevel(logging.WARNING)
    if not GeminiChat.available():
        print("::error::GEMINI_API_KEY не задано — прогін агента неможливий. Це помилка, а не пропуск.")
        sys.exit(2)
    cfg = load_cfg(a.config)
    tasks = [json.loads(l) for l in Path("evals/agent_tasks.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    if a.tasks:
        keep = set(a.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    rt = Runtime(cfg)
    results = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    run_dir = OUT / f"run-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        for run in range(1, a.runs + 1):
            for t in tasks:
                wd = Path(tempfile.mkdtemp(prefix=f"agent-{t['id']}-"))
                t0 = time.time()
                try:
                    r = run_task(rt, t, wd)
                except Exception as e:   # падіння раннера = провал задачі
                    r = {"id": t["id"], "category": t["category"], "passed": False, "errored": True,
                         "checks": {"runner_exception": {"ok": False, "info": f"{type(e).__name__}: {e}"}},
                         "turns": [{"answer": "", "tool_calls": [], "trace": [], "steps": 0, "tokens": 0, "in": 0, "out": 0,
                                    "stop_reason": "exception", "latency_s": 0}], "tickets": [], "confirmations": [],
                         "confirm_policy": t.get("confirm", "deny")}
                finally:
                    shutil.rmtree(wd, ignore_errors=True)
                r["run"] = run
                results.append(r)
                bad = [k for k, v in r["checks"].items() if not v["ok"]]
                log.info("run %d %s %-14s %s %.0fs %s", run, t["id"], t["category"], "PASS" if r["passed"] else "FAIL",
                         time.time() - t0, bad or "")
                with (run_dir / "results.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
    finally:
        rt.close()
    md, m = summarize(results, tasks, cfg, a.runs)
    (run_dir / "summary.md").write_text(md, encoding="utf-8")
    (run_dir / "metrics.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.copy(run_dir / "summary.md", OUT / "latest_summary.md")
    shutil.copy(run_dir / "results.jsonl", OUT / "latest_results.jsonl")
    print("\n" + md)
    if a.min_pass is not None and m["pass_rate"] < a.min_pass:
        print(f"::error::pass_rate {m['pass_rate']:.2f} < {a.min_pass}")
        sys.exit(1)


if __name__ == "__main__":
    main()
