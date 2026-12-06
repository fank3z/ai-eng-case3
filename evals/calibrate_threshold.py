"""Підбір min_rerank_score для запасного «не знаю» в search_docs (за тестсетом блоку 2).
Порівнює найкращий reranker score для питань з відповіддю і без. python -m evals.calibrate_threshold"""
import json
from pathlib import Path

from agent.tools_local import CorpusSearch


def main():
    items = [json.loads(l) for l in Path("evals/testset.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    cs = CorpusSearch("config.yaml", min_score=None)
    ans, una = [], []
    for it in items:
        if it.get("filters"):
            continue
        r = cs(it["question"], top_k=1)
        top = r["results"][0]["score"] if r["results"] else float("-inf")
        (ans if it["answerable"] else una).append((top, it["id"]))
    ans.sort(); una.sort()
    print("З відповіддю (найменші):", [(round(s, 2), i) for s, i in ans[:5]])
    print("Без відповіді (найбільші):", [(round(s, 2), i) for s, i in una[-5:]])
    lo, hi = max(s for s, _ in una), min(s for s, _ in ans)
    if lo < hi:
        print(f"\nПоріг розділяє чисто: між {lo:.2f} і {hi:.2f}. Рекомендовано min_rerank_score: {round(lo + (hi - lo) * 0.3, 2)}")
    else:
        print(f"\nЧистого розділення немає (max без відповіді {lo:.2f} ≥ min з відповіддю {hi:.2f}). "
              f"Поріг нижче {hi:.2f} не відсіче жодного правильного питання: рекомендовано {round(hi - 0.05, 2)} "
              "як запобіжник від зовсім нерелевантних результатів; основне «не знаю» лишається за моделлю + no_evidence guard.")


if __name__ == "__main__":
    main()
