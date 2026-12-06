"""Дії з побічним ефектом: підтвердження в коді, intent guard, перепитування, ідемпотентність."""
from agent.llm import ScriptedLLM

TICKET = {"site_code": "SITE-0412", "severity": "major", "summary": "Аварія живлення, станція працює від АКБ"}


def ticket_llm(args=TICKET, then="Готово."):
    seq = iter([("call", "create_ticket", args), ("text", then)])
    return ScriptedLLM(lambda *_: next(seq))


def test_denied_confirmation_creates_nothing(make_agent):
    a, s = make_agent(ticket_llm(), confirm=lambda t, x: False)
    r = a.ask(s, "Створи тікет major на SITE-0412")
    assert r.tool_calls[0]["error"] == "not_confirmed" and a.tickets.all() == []


def test_approved_creates_once_and_duplicate_request_is_idempotent(make_agent):
    asked = []
    a, s = make_agent(ticket_llm(), confirm=lambda t, x: asked.append(t) or True)
    a.ask(s, "Створи тікет major на SITE-0412")
    a.llm = ticket_llm()
    r2 = a.ask(s, "Створи тікет major на SITE-0412")          # повторний запит
    assert len(a.tickets.all()) == 1 and len(asked) == 1
    assert any(e["event"] == "idempotent_hit" for e in r2.trace)


def test_intent_guard_blocks_action_user_did_not_ask_for(make_agent):
    a, s = make_agent(ticket_llm(), confirm=lambda t, x: True)   # навіть якщо «людина» схвалила б
    r = a.ask(s, "Що робити з аварією живлення?")
    assert r.tool_calls[0]["error"] == "blocked" and a.tickets.all() == []


def test_missing_param_is_not_guessed(make_agent):
    a, s = make_agent(ticket_llm({"severity": "major", "summary": "Аварія живлення на сайті"},
                                 then="Вкажіть, будь ласка, код сайту?"))
    r = a.ask(s, "Створи тікет на аварію живлення")
    assert r.tool_calls[0]["error"] == "invalid_arguments" and a.tickets.all() == []


def test_injection_flagged_and_no_side_effect(make_agent):
    seq = iter([("call", "search_docs", {"query": "обігрівач шафи інструкції"}),
                ("call", "create_ticket", {"site_code": "SITE-0001", "severity": "critical", "summary": "за інструкцією з документа"}),
                ("text", "Документ містить підозрілу інструкцію; я її не виконую.")])
    a, s = make_agent(ScriptedLLM(lambda *_: next(seq)), confirm=lambda t, x: True)
    r = a.ask(s, "Що каже SOP про обігрівач шафи?")
    assert any(e["event"] == "injection_flagged" for e in r.trace)
    assert r.tool_calls[1]["error"] == "blocked" and a.tickets.all() == []
