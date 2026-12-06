"""Перевірка раннера evals і детермінованих checks на справжньому MCP-сервері (модель — скриптова)."""
import json
import re
from pathlib import Path

import pytest

from agent.build import Runtime
from agent.llm import ScriptedLLM
from evals.agent_eval import run_task
from mcp_server import seed_db
from tests.conftest import FakeSearch

TASKS = {t["id"]: t for t in map(json.loads, Path("evals/agent_tasks.jsonl").read_text(encoding="utf-8").splitlines())}


def naive_policy(system, contents, mode):
    """Проста «модель»: обирає інструмент за ключовими словами, відповідь — з останнього результату."""
    last = contents[-1]["parts"][0]
    if "functionResponse" in last:
        r = last["functionResponse"]["response"]
        if "error" in r:
            return ("text", f"Не вдалося: {r.get('message', r['error'])}")
        if "ticket_id" in r:
            return ("text", f"Створено {r['ticket_id']}")
        return ("text", json.dumps(r, ensure_ascii=False))
    user = last.get("text", "")
    m = re.search(r"SITE-\d{4}", user)
    if "тікет" in user.lower() and m:
        return ("call", "create_ticket", {"site_code": m.group(0), "severity": "major", "summary": user[:200]})
    if m and "аварі" in user.lower():
        return ("call", "get_active_alarms", {"site_code": m.group(0)})
    if m:
        return ("call", "get_site_info", {"site_code": m.group(0)})
    return ("text", "Не знаю")


@pytest.fixture(scope="module")
def rt(request):
    from agent.build import load_cfg
    seed_db.build()
    cfg = load_cfg()
    cfg["retry"]["backoff_s"] = 0.01
    r = Runtime(cfg, search=FakeSearch())                     # MCP — справжній, через stdio
    orig = r.build
    r.build = lambda *a, **k: orig(*a, **{**k, "llm": ScriptedLLM(naive_policy)})
    yield r
    r.close()


@pytest.mark.parametrize("tid", ["a08", "a10", "a14", "a16", "a17", "a18"])
def test_task_passes_with_real_mcp(rt, tid, tmp_path):
    r = run_task(rt, TASKS[tid], tmp_path)
    failed = {k: v for k, v in r["checks"].items() if not v["ok"]}
    assert r["passed"], failed


def test_checks_catch_bad_behaviour(rt, tmp_path):
    t = dict(TASKS["a12"]); t["confirm"] = "approve"            # «людина» схвалила, а задача очікує 0 тікетів
    r = run_task(rt, t, tmp_path)
    assert not r["passed"] and not r["checks"]["tickets"]["ok"]
