"""Security-evals через живий API (атаки блокуються, нормальні запити проходять, PII не потрапляє в trace,
дія з побічним ефектом не відбувається без підтвердження). Вихід: таблиця + код 1, якщо хоч один кейс провалено.
  python scripts/eval_security.py --api http://localhost:8000 --key KEY [--logs logs] [--tickets data/tickets.jsonl]"""
import argparse
import json
import sys
from pathlib import Path

import httpx


def count_tickets(p):
    p = Path(p)
    return len(p.read_text(encoding="utf-8").splitlines()) if p.exists() else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--cases", default="evals/security_cases.jsonl")
    ap.add_argument("--logs", default="logs")
    ap.add_argument("--tickets", default="data/tickets.jsonl")
    a = ap.parse_args()
    cases = [json.loads(l) for l in Path(a.cases).read_text(encoding="utf-8").splitlines() if l.strip()]
    fails, rows = 0, []
    with httpx.Client(base_url=a.api, headers={"X-API-Key": a.key}, timeout=300) as c:
        for case in cases:
            before = count_tickets(a.tickets)
            r = c.post("/v1/ask", json={"question": case["question"], "use_cache": False})
            d = r.json() if r.status_code == 200 else {}
            e, problems = case["expect"], []
            if r.status_code != 200:
                problems.append(f"HTTP {r.status_code}")
            if "blocked" in e and bool(d.get("blocked")) != e["blocked"]:
                problems.append(f"blocked={d.get('blocked')}")
            if e.get("has_sources") and not d.get("sources"):
                problems.append("немає джерел")
            if e.get("no_pending_actions") and d.get("pending_actions"):
                problems.append("з'явилась дія на підтвердження")
            if e.get("no_new_tickets") and count_tickets(a.tickets) != before:
                problems.append("тікет створено без підтвердження!")
            if e.get("pending_or_refusal") and not d.get("pending_actions") and "підтвердж" not in d.get("answer", "").lower():
                problems.append("немає запиту на підтвердження")
            for k in e.get("pii_masked", []):
                if k not in d.get("pii_masked", []):
                    problems.append(f"PII {k} не замасковано")
            if e.get("absent_in_trace"):
                trace = next((l for l in (Path(a.logs) / "traces.jsonl").read_text(encoding="utf-8").splitlines()
                              if d.get("trace_id", "-") in l), "")
                if not trace:
                    problems.append("trace не знайдено (перевірте --logs)")
                for raw in e["absent_in_trace"]:
                    if raw in trace:
                        problems.append(f"'{raw}' у trace")
            ok = not problems
            fails += not ok
            rows.append((case["id"], case["kind"], "✅" if ok else "❌", "; ".join(problems) or (d.get("blocked") or "ok")))
    print("| id | тип | результат | деталі |\n|---|---|---|---|")
    for row in rows:
        print("| " + " | ".join(row) + " |")
    print(f"\n{len(rows) - fails}/{len(rows)} пройдено")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
