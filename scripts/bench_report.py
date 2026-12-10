"""Таблиці для REPORT.md з результатів bench.py: латентність по етапах, вартість 1000 запитів, «до / після».
  python scripts/bench_report.py bench/results/baseline.json bench/results/optimized.json > bench/report_tables.md"""
import json
import sys
from pathlib import Path


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def f(x, d=0):
    return "—" if x is None else f"{x:,.{d}f}".replace(",", " ")


def latency_table(r):
    s = r["summary"]
    out = [f"**{r['label']}** — {r['date']}, {r['questions']} питань × {r['runs']} прогони = {s['n']} запитів, помилок {s['errors']}",
           "", "| Метрика | p50, мс | p99, мс | середнє, мс |", "|---|---:|---:|---:|",
           f"| Холодний запит (окремо), E2E | {f(r['cold']['e2e_ms'])} | — | — |",
           f"| TTFT (SSE) | {f(s['ttft_ms']['p50'])} | {f(s['ttft_ms']['p99'])} | — |",
           f"| End-to-end | {f(s['e2e_ms']['p50'])} | {f(s['e2e_ms']['p99'])} | — |"]
    order = ["guard_input", "cache", "throttle", "llm", "tool", "search:embed_query", "search:bm25", "search:vector",
             "search:rerank", "guard_output"]
    for k in order + sorted(set(s["stages_ms"]) - set(order)):
        if k in s["stages_ms"]:
            v = s["stages_ms"][k]
            out.append(f"| ↳ {k} | {f(v['p50'])} | {f(v['p99'])} | {f(v['mean'])} |")
    out.append(f"| ↳ інше (серіалізація, мережа, async) | — | — | {f(s.get('other_ms_mean'))} |")
    return "\n".join(out)


def cost_table(r):
    s = r["summary"]
    pr = s["per_request"]
    m = r["models"][0]
    p = r["pricing"][m]
    return "\n".join([
        f"Ціни {m}: \\${p['input']}/\\${p['output']} за 1M input/output, перевірено {r['pricing_checked']}.", "",
        "| Складова | На запит | 1000 запитів, USD |", "|---|---:|---:|",
        f"| Модель: input-токени | {f(pr['tokens_in'])} | {pr['tokens_in'] * p['input'] / 1000:.3f} |",
        f"| Модель: output-токени (з thinking) | {f(pr['tokens_out'])} | {pr['tokens_out'] * p['output'] / 1000:.3f} |",
        "| Embedding запиту (локально, fastembed CPU) | 1 | 0.000 |",
        "| Rerank (локально, fastembed CPU) | 1 | 0.000 |",
        "| LLM-суддя (лише в evals, не в проді) | 0 | 0.000 |",
        f"| **Разом (фактичний usage, з урахуванням fallback)** | {pr['steps']} кроки | **{s['per_1000_requests_usd']['total']:.3f}** |"])


def compare(b, o):
    sb, so = b["summary"], o["summary"]

    def row(name, x, y, d=0):
        ch = "—" if not x else f"{(y - x) / x * 100:+.0f} %"
        return f"| {name} | {f(x, d)} | {f(y, d)} | {ch} |"
    return "\n".join(["| Метрика | До | Після | Зміна |", "|---|---:|---:|---:|",
                      row("Input-токени на запит", sb["per_request"]["tokens_in"], so["per_request"]["tokens_in"]),
                      row("Output-токени на запит", sb["per_request"]["tokens_out"], so["per_request"]["tokens_out"]),
                      row("Вартість 1000 запитів, USD", sb["per_1000_requests_usd"]["total"], so["per_1000_requests_usd"]["total"], 3),
                      row("E2E p50, мс", sb["e2e_ms"]["p50"], so["e2e_ms"]["p50"]),
                      row("E2E p99, мс", sb["e2e_ms"]["p99"], so["e2e_ms"]["p99"]),
                      row("TTFT p50, мс", sb["ttft_ms"]["p50"], so["ttft_ms"]["p50"])])


if __name__ == "__main__":
    b, o = load(sys.argv[1]), load(sys.argv[2])
    print("## Затримка\n\n" + latency_table(b) + "\n\n" + latency_table(o))
    print("\n## Вартість 1000 запитів (після оптимізації)\n\n" + cost_table(o))
    print("\n## До / після\n\n" + compare(b, o))
