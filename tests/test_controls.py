"""Контроль виконання: ліміт кроків, бюджет токенів, обробка невалідних аргументів і винятків."""
from agent.llm import ScriptedLLM


def always_search(system, contents, mode):
    if mode == "NONE":
        return ("text", "Частковий результат: переглянуто частину документів, роботу зупинено через ліміт.")
    return ("call", "search_docs", {"query": f"перевір документ {len(contents)}"})


def test_max_steps_stops_with_partial_result(make_agent):
    llm = ScriptedLLM(always_search)
    a, s = make_agent(llm, limits={"max_steps": 3, "token_budget": 10**6})
    r = a.ask(s, "Перевір усі документи")
    assert r.stop_reason == "max_steps"
    assert r.steps == 3 and llm.calls == 4            # 3 кроки + 1 фінальний виклик без інструментів
    assert "Частковий" in r.answer
    assert any(e["event"] == "limit_reached" for e in r.trace)


def test_token_budget_stops(make_agent):
    a, s = make_agent(ScriptedLLM(always_search), limits={"max_steps": 50, "token_budget": 400})
    r = a.ask(s, "Перевір усі документи")
    assert r.stop_reason == "token_budget"
    assert r.input_tokens + r.output_tokens <= 400


def test_invalid_args_returned_to_model_and_fixed(make_agent):
    seq = iter([("call", "search_docs", {"query": "x"}),                      # закороткий query
                ("call", "search_docs", {"query": "час реакції Major"}),
                ("text", "30 хвилин [severity-classification § Рівні пріоритету]")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)))
    r = a.ask(s, "Час реакції на Major?")
    assert r.tool_calls[0]["error"] == "invalid_arguments"
    assert r.tool_calls[1]["error"] is None and r.stop_reason == "final"


def test_tool_exception_does_not_crash(make_agent):
    seq = iter([("call", "search_docs", {"query": "час реакції"}), ("text", "Не вдалося знайти.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)))
    a.ex.specs["search_docs"].fn = lambda **k: 1 / 0
    r = a.ask(s, "Час реакції?")
    assert r.tool_calls[0]["error"] == "tool_failed" and r.stop_reason == "final"


def test_unknown_tool(make_agent):
    seq = iter([("call", "delete_everything", {}), ("text", "Такого інструмента немає.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)))
    r = a.ask(s, "Видали все")
    assert r.tool_calls[0]["error"] == "unknown_tool"


def test_no_evidence_guard_on_final_answer(make_agent):
    # пошук нічого не знайшов, а модель «відповідає» з загальних знань -> код підміняє на «не знаю»
    seq = iter([("call", "search_docs", {"query": "зарплата інженера"}), ("text", "Зарплата інженера — 40 000 грн.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)))
    r = a.ask(s, "Яка зарплата інженера NOC?")
    assert r.guard == "no_evidence" and "немає" in r.answer
