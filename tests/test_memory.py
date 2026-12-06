"""Пам'ять: стиснення короткострокової, TTL/upsert довгострокової, feedback змінює наступний промпт."""
import json
from datetime import datetime, timedelta, timezone

from agent.llm import ScriptedLLM
from agent.memory import LongTermMemory, ShortTermMemory


def test_short_term_compacts_old_turns():
    m = ShortTermMemory(max_tokens=300, keep_recent=2)
    for i in range(5):
        m.add(f"питання {i} " * 10, f"відповідь {i} " * 10, facts={"site_code": f"SITE-000{i}"})
    assert len(m.turns) == 2                                  # останні репліки дослівно
    assert "SITE-0002" in m.summary                           # старіші стиснуті в підсумок з фактами
    from agent.memory import est_tokens
    assert est_tokens(m.summary) <= 150                       # підсумок теж обмежений (найстаріше видаляється)
    assert m.contents()[0]["parts"][0]["text"].startswith("[Підсумок")


def test_long_term_upsert_and_ttl(tmp_path):
    lt = LongTermMemory(tmp_path, "u1", ttl_days=30)
    lt.remember("answer_style", "детально")
    lt.remember("answer_style", "коротко")                 # нове значення замінює старе
    assert [i["value"] for i in lt.items] == ["коротко"]
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    lt.items.append({"kind": "preference", "key": "role", "value": "noc", "source": "user", "updated_at": old})
    lt.path.write_text(json.dumps(lt.items), encoding="utf-8")
    assert [i["key"] for i in LongTermMemory(tmp_path, "u1", ttl_days=30).items] == ["answer_style"]


def test_feedback_changes_next_prompt(make_agent):
    seen = []
    def policy(system, contents, mode):
        seen.append(system)
        return ("text", "Відповідь")
    a, s = make_agent(ScriptedLLM(policy))
    a.ask(s, "Який пріоритет у аварії 26235?")
    s.long.add_feedback(s.last_q, s.last_a, -1, "Коли кажеш пріоритет, завжди додавай час реакції NOC")
    a.ask(s, "Який пріоритет у аварії 25680?")
    assert "час реакції" not in seen[0] and "завжди додавай час реакції" in seen[1]
