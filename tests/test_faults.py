"""Збої інструментів: таймаут / 503 / 429 з retry і чесною відмовою, зміна формату API, обрив після дії."""
import time

from agent.llm import ScriptedLLM


def search_then(answer):
    seq = iter([("call", "search_docs", {"query": "час реакції Major"}), ("text", answer)])
    return ScriptedLLM(lambda *_: next(seq))


def test_503_retries_then_honest_unavailable_guard(make_agent):
    # модель «вигадує» відповідь, хоча інструмент впав — guard у коді її замінює
    a, s = make_agent(search_then("Час реакції 30 хвилин."), faults={"kinds": ["503"], "tools": ["search_docs"]})
    r = a.ask(s, "Час реакції на Major?")
    errs = [e for e in r.trace if e["event"] == "tool_error"]
    assert len(errs) == 3                                  # 3 спроби з backoff
    assert r.tool_calls[0]["error"] == "service_unavailable"
    assert r.guard == "unavailable_no_evidence" and "недоступн" in r.answer


def test_timeout_is_enforced(make_agent):
    a, s = make_agent(search_then("Сервіс недоступний."), faults={"kinds": ["timeout"], "tools": ["search_docs"]})
    t0 = time.time()
    r = a.ask(s, "Час реакції на Major?")
    assert r.tool_calls[0]["error"] == "service_unavailable"
    assert any("TimeoutError" in e.get("error", "") for e in r.trace if e["event"] == "tool_error")
    assert time.time() - t0 < 5


def test_transient_429_recovers_on_retry(make_agent):
    a, s = make_agent(search_then("30 хвилин [severity-classification § Рівні пріоритету]"),
                      faults={"kinds": ["429"], "tools": ["search_docs"], "times": 1})
    r = a.ask(s, "Час реакції на Major?")
    assert r.tool_calls[0]["error"] is None and "30 хвилин" in r.answer


def test_schema_change_visible_in_trace_not_silent_none(make_agent):
    seq = iter([("call", "get_site_info", {"site_code": "SITE-0412"}), ("text", "Сервіс повернув некоректні дані.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)), faults={"kinds": ["schema"], "tools": ["get_site_info"]})
    r = a.ask(s, "Який вендор на SITE-0412?")
    assert r.tool_calls[0]["error"] == "bad_tool_response"
    ev = [e for e in r.trace if e["event"] == "schema_error"]
    assert ev and "site_code_v2" in ev[0]["got_keys"]


def test_side_effect_not_retried_without_key_but_idempotent_with_drop(make_agent):
    seq = iter([("call", "create_ticket", {"site_code": "SITE-0412", "severity": "major",
                                           "summary": "Аварія живлення, станція на АКБ"}), ("text", "Тікет створено.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)), faults={"kinds": ["drop"], "tools": ["create_ticket"], "times": 1})
    r = a.ask(s, "Створи тікет major на SITE-0412: аварія живлення")
    assert len(a.tickets.all()) == 1                       # дія виконалась один раз
    assert r.tool_calls[0]["error"] is None                # retry з тим самим ключем повернув існуючий тікет


def test_drop_reports_new_ticket_not_duplicate(make_agent):
    seq = iter([("call", "create_ticket", {"site_code": "SITE-0412", "severity": "major",
                                           "summary": "Аварія живлення, станція на АКБ"}), ("text", "Тікет створено.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)), faults={"kinds": ["drop"], "tools": ["create_ticket"], "times": 1})
    r = a.ask(s, "Створи тікет major на SITE-0412: аварія живлення")
    assert len(a.tickets.all()) == 1
    assert any(e["event"] == "recovered_after_drop" for e in r.trace)
    assert all(v["duplicate"] is False for v in a.ex.ledger.values())


def test_system_prompt_v2_rules():
    from agent.core import load_system_prompt
    p = load_system_prompt("v2")
    assert "⚠️ Конфлікт джерел" in p and "ОБОВ'ЯЗКОВО виконай хоча б один search_docs" in p
