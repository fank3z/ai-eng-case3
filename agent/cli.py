"""Інтерактивний агент.  python -m agent.cli  [--user bohdan] [--once "питання"]
Команди: /good — відповідь корисна; /bad <виправлення> — оцінка і виправлення; /new — нова сесія; /quit."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from dotenv import load_dotenv

from .build import Runtime, load_cfg
from .llm import GeminiChat


def confirm_cli(tool: str, args: dict) -> bool:
    print(f"\n⚠️  Агент хоче виконати дію з побічним ефектом: {tool}\n   {json.dumps(args, ensure_ascii=False)}")
    return input("   Підтвердити? [y/N]: ").strip().lower() in ("y", "yes", "т", "так")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="local-user")
    ap.add_argument("--once")
    ap.add_argument("--trace", action="store_true")
    a = ap.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.WARNING)
    if not GeminiChat.available():
        sys.exit("GEMINI_API_KEY не задано в .env")
    cfg = load_cfg()
    rt = Runtime(cfg)
    agent = rt.build(confirm_cli, cfg["tickets_path"])
    s = rt.session(agent, a.user, cfg["memory"]["long_term_dir"])
    try:
        while True:
            q = a.once or input("\nВи: ").strip()
            if not q:
                continue
            if q == "/quit":
                break
            if q == "/new":
                s = rt.session(agent, a.user, cfg["memory"]["long_term_dir"]); print("[нова сесія]"); continue
            if q.startswith("/good") or q.startswith("/bad"):
                corr = q.split(" ", 1)[1].strip() if " " in q else None
                s.long.add_feedback(s.last_q, s.last_a, 1 if q.startswith("/good") else -1, corr)
                print("[відгук збережено" + (" — виправлення застосовуватиметься в наступних відповідях]" if corr else "]"))
                continue
            r = agent.ask(s, q)
            print(f"\nАгент: {r.answer}")
            print(f"[кроки {r.steps}, токени {r.input_tokens + r.output_tokens}, інструменти "
                  f"{[c['name'] for c in r.tool_calls]}, stop={r.stop_reason}{', guard=' + r.guard if r.guard else ''}]")
            if a.trace:
                print(json.dumps(r.trace, ensure_ascii=False, indent=1))
            if a.once:
                break
    finally:
        rt.close()


if __name__ == "__main__":
    main()
