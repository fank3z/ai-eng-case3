"""Крок 1: API-шар. Усі тести offline: модель, Redis і пошук підмінені (dependency_overrides)."""
import asyncio
import ast
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gw_fakes import API_KEY, LOW_KEY, call_turn, text_turn
from gateway import cache as C
from gateway import ratelimit as RL


def parse_sse(text):
    out = []
    for block in text.strip().split("\n\n"):
        ev = data = None
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        out.append((ev, data))
    return out


# ---------- схеми / 422 ----------
@pytest.mark.parametrize("body", [{}, {"question": ""}, {"question": "x" * 2001}, {"question": "ок?", "extra": 1},
                                  {"question": "ок?", "session_id": "bad id!"}, {"question": 123}])
def test_invalid_request_is_422(api, body):
    r = api.post("/v1/ask", json=body)
    assert r.status_code == 422, r.text


def test_bad_json_is_422(api):
    r = api.post("/v1/ask", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422


def test_missing_api_key_401(api):
    r = api.post("/v1/ask", json={"question": "Що таке Major?"}, headers={"X-API-Key": ""})
    assert r.status_code == 401


def test_ask_json_has_answer_sources_usage_and_stages(api):
    r = api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert "[severity-classification]" in d["answer"]
    assert d["sources"] == ["severity-classification"]
    assert d["usage"]["tokens_in"] > 0 and d["usage"]["cost_usd"] > 0
    assert {"guard_input", "llm", "tool", "guard_output"} <= set(d["stages_ms"])
    assert d["cached"] is False and d["fallback"] is False


def test_sse_stream_meta_tokens_done(api):
    r = api.post("/v1/ask/stream", json={"question": "Що таке аварія рівня Major?"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    ev = parse_sse(r.text)
    assert ev[0][0] == "meta" and ev[-1][0] == "done"
    tokens = "".join(d["text"] for e, d in ev if e == "token")
    assert tokens.strip() == ev[-1][1]["answer"].strip()
    assert ev[-1][1]["replaced"] is False


def test_sse_error_event_when_all_models_down(api):
    for m in api.provider.models:
        api.backend.fail[m] = "503"
    ev = parse_sse(api.post("/v1/ask/stream", json={"question": "Що таке аварія рівня Major?"}).text)
    assert ev[-1][0] == "error" and ev[-1][1]["status"] == 503


# ---------- кеш ----------
def test_cache_hit_on_normalized_question(api):
    a = api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"}).json()
    n = len(api.backend.calls)
    b = api.post("/v1/ask", json={"question": "  що ТАКЕ аварія   рівня major "}).json()
    assert b["cached"] is True and b["answer"] == a["answer"]
    assert len(api.backend.calls) == n, "кеш не має викликати модель"


def test_cache_key_depends_on_prompt_model_role_corpus(api):
    cfg = api.cfg
    base = C.cache_key("q", ["m1"], cfg, "noc", 1, "c1")
    cfg2 = {**cfg, "prompts": {**cfg["prompts"], "system": cfg["prompts"]["system"] + "-changed"}}
    assert base != C.cache_key("q", ["m1"], cfg2, "noc", 1, "c1")       # версія промпту
    assert base != C.cache_key("q", ["m2"], cfg, "noc", 1, "c1")        # модель
    assert base != C.cache_key("q", ["m1"], cfg, "field", 1, "c1")      # роль доступу
    assert base != C.cache_key("q", ["m1"], cfg, "noc", 1, "c2")        # корпус
    assert base != C.cache_key("q", ["m1"], cfg, "noc", 2, "c1")        # версія кешу
    assert base == C.cache_key("Q ", ["m1"], cfg, "noc", 1, "c1")       # нормалізація


def test_ttl_is_set(api):
    api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"})
    keys = asyncio.run(api.redis.keys("cache:*"))
    ttls = [asyncio.run(api.redis.ttl(k)) for k in keys]
    assert keys and all(t > 0 for t in ttls)


def test_errors_are_not_cached(api):
    for m in api.provider.models:
        api.backend.fail[m] = "503"
    r = api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "60"
    assert asyncio.run(api.redis.keys("cache:*")) == []
    api.backend.fail.clear()
    r = api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"})
    assert r.status_code == 200 and r.json()["cached"] is False


def test_live_data_and_sessions_not_cached(make_api):
    def policy(model, system, contents, mode):
        last = contents[-1]["parts"][0]
        if "functionResponse" in last:
            return text_turn("SITE-0412: Huawei, регіон kyiv.")
        return call_turn("get_site_info", {"site_code": "SITE-0412"})
    app, backend, *_ = make_api(policy)
    with TestClient(app) as c:
        c.headers["X-API-Key"] = API_KEY
        for _ in range(2):
            assert c.post("/v1/ask", json={"question": "Паспорт SITE-0412"}).json()["cached"] is False
        for _ in range(2):
            assert c.post("/v1/ask", json={"question": "Паспорт SITE-0412", "session_id": "s-1234"}).json()["cached"] is False


# ---------- rate limit / бюджет ----------
def test_rate_limit_429_with_retry_after(api):
    codes = [api.post("/v1/ask", json={"question": f"Питання номер {i} про аварії"}, headers={"X-API-Key": LOW_KEY})
             for i in range(4)]
    assert [r.status_code for r in codes[:3]] != [429] * 3
    assert codes[3].status_code == 429
    assert 1 <= int(codes[3].headers["Retry-After"]) <= 61


def test_rate_limit_incr_expire_in_one_transaction(api):
    r = asyncio.run(RL.check_rate(api.redis, "k", 5, 60, now=1_000_000.0))
    assert r.allowed
    key = f"rl:k:{int(1_000_000 // 60)}"
    assert asyncio.run(api.redis.ttl(key)) > 0, "лічильник без TTL житиме вічно"
    src = Path("gateway/ratelimit.py").read_text(encoding="utf-8")
    assert "pipeline(transaction=True)" in src


def test_daily_token_budget_429(api):
    # бюджет low-ключа 300 токенів: перший запит витрачає ~265, другий ще дозволений (<300) і перевищує, третій — 429
    statuses = []
    for i in range(3):
        statuses.append(api.post("/v1/ask", json={"question": f"Аварія Major варіант {i}"},
                                 headers={"X-API-Key": LOW_KEY}))
    assert statuses[-1].status_code == 429
    assert "бюджет" in statuses[-1].json()["detail"]
    assert int(statuses[-1].headers["Retry-After"]) <= 86400


# ---------- фонові задачі ----------
def test_job_202_and_status(api):
    r = api.post("/v1/jobs", json={"questions": ["Що таке аварія рівня Major?", "Що таке Major для аварії?"]})
    assert r.status_code == 202
    jid = r.json()["job_id"]
    st = api.get(f"/v1/jobs/{jid}").json()          # TestClient виконує BackgroundTasks одразу після відповіді
    assert st["status"] == "done" and st["progress"] == 2 and len(st["results"]) == 2
    assert api.get("/v1/jobs/unknown").status_code == 404


def test_job_from_other_client_is_hidden(api):
    jid = api.post("/v1/jobs", json={"questions": ["Що таке аварія рівня Major?"]}).json()["job_id"]
    assert api.get(f"/v1/jobs/{jid}", headers={"X-API-Key": LOW_KEY}).status_code == 404


def test_running_job_becomes_lost_after_restart(make_api):
    from gateway.app import reconcile_jobs
    app, backend, provider, redis, s, cfg = make_api()
    job = {"job_id": "j1", "status": "running", "progress": 1, "total": 3, "results": [], "error": None,
           "client": "noc-test", "instance": "old-proc"}
    asyncio.run(redis.set("job:j1", json.dumps(job)))
    asyncio.run(redis.sadd("jobs:active", "j1"))
    with TestClient(app) as c:                         # новий процес = новий instance -> reconcile у lifespan
        st = c.get("/v1/jobs/j1", headers={"X-API-Key": API_KEY}).json()
    assert st["status"] == "lost" and "перезапуст" in st["error"]


# ---------- async: сервер не обслуговує по одному ----------
def test_concurrent_requests_are_not_serialized(make_api):
    app, backend, *_ = make_api(delay=0.4)

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t", headers={"X-API-Key": API_KEY}) as c:
                t0 = time.perf_counter()
                rs = await asyncio.gather(*[c.post("/v1/ask", json={"question": f"Аварія Major номер {i}"})
                                            for i in range(10)])
                return time.perf_counter() - t0, rs
    dur, rs = asyncio.run(run())
    assert all(r.status_code == 200 for r in rs)
    # 10 запитів × 2 виклики моделі × 0.4 с = 8 с послідовно; паралельно ≈ 0.8–1.5 с
    assert dur < 3.0, f"запити серіалізуються: {dur:.1f} с"


def test_no_sync_http_or_sleep_inside_async_def():
    bad = []
    for p in Path("gateway").glob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]:
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                    if (n.func.value.id, n.func.attr) in {("time", "sleep"), ("requests", "post"), ("requests", "get")}:
                        bad.append(f"{p}:{n.lineno}")
        assert "import requests" not in p.read_text(encoding="utf-8")
    assert not bad, bad


def test_metrics_endpoint_has_four_signals(api):
    api.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"})
    m = api.get("/metrics").text
    for name in ["api_request_duration_seconds", "api_requests_total", "provider_errors_total",
                 "guardrail_blocks_total", "answers_idk_total", "budget_used_ratio", "jobs_queued", "api_inflight_requests"]:
        assert name in m, name
