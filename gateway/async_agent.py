"""Async-цикл агента блоку 3 для API. Логіку блоку 3 перевикористано: інструменти, Executor (валідація, таймаути,
retry, схеми, intent guard, ідемпотентність), guards «не знаю». Змінено лише транспорт:
- модель — через ProviderGateway (httpx.AsyncClient, failover);
- інструменти — Executor.call у потоці (asyncio.to_thread), щоб не блокувати event loop;
- кожен етап пишеться в Trace (tool:*, search:bm25/vector/rerank, llm:*)."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

from agent.executor import CallContext
from agent.llm import fn_response_part
from .metrics import STAGE_LATENCY
from .tracing import tls_collector_set

IDK_RE = re.compile(r"немає|не знайдено|не вдалося|недоступн|не можу", re.I)


@dataclass
class RunResult:
    answer: str
    stop_reason: str
    steps: int
    tokens_in: int
    tokens_out: int
    tool_calls: list = field(default_factory=list)
    agent_trace: list = field(default_factory=list)
    models: list = field(default_factory=list)
    fallback: bool = False
    doc_ids: set = field(default_factory=set)
    source_text: str = ""
    guard: str | None = None


def instrument_tools(agent, trace):
    """Обгортає інструменти цього запиту таймерами (і збирачем підетапів пошуку)."""
    for name, spec in agent.ex.specs.items():
        inner = spec.fn

        def make(inner=inner, name=name):
            def fn(**kw):
                sub = []
                tls_collector_set(sub)
                t0 = trace.now_ms()
                ok = True
                try:
                    return inner(**kw)
                except Exception:
                    ok = False
                    raise
                finally:
                    tls_collector_set(None)
                    dur = trace.now_ms() - t0
                    trace.add_span(f"tool:{name}", t0, dur, ok=ok)
                    STAGE_LATENCY.labels(f"tool:{name}").observe(dur / 1000)
                    for label, ms in sub:
                        trace.add_span(label, t0, ms)
                        STAGE_LATENCY.labels(label).observe(ms / 1000)
            return fn
        spec.fn = make()


async def run_agent(agent, session, question: str, provider, trace, stream_cb=None, timeout_s: float = 120) -> RunResult:
    lim = agent.lim
    loop_deadline = time.monotonic() + min(timeout_s, lim["request_timeout_s"])
    ctx = CallContext(session_id=session.id, user_text=question)
    contents = session.short.contents() + [{"role": "user", "parts": [{"text": question}]}]
    system = agent._system(session)
    steps = tin = tout = 0
    calls_log, models = [], []
    answer, stop = "", None
    fallback = False
    pinned = None          # після fallback решта кроків — одразу на робочу модель
    while True:
        reason = None
        if steps >= lim["max_steps"]:
            reason = "max_steps"
        elif tin + tout >= lim["token_budget"] * lim.get("finalize_at", 0.85):
            reason = "token_budget"
        elif time.monotonic() > loop_deadline - lim.get("finalize_reserve_s", 15):
            reason = "request_timeout"
        if reason:
            stop = reason
            trace.event("limit_reached", reason=reason)
            note = {"max_steps": "ліміт кроків", "token_budget": "бюджет токенів", "request_timeout": "ліміт часу"}[reason]
            msg = (f"СИСТЕМА: досягнуто {note}. Інструменти недоступні. Дай частковий результат з того, що вже знайдено, "
                   f"з джерелами, і скажи, що роботу зупинено через {note}.")
            res = await provider.call(system, contents + [{"role": "user", "parts": [{"text": msg}]}], agent.tools,
                                      "NONE", trace, stream_cb, None, pinned=pinned)
            tin += res.turn.input_tokens
            tout += res.turn.output_tokens
            models.append(res.model)
            answer = res.turn.text or f"Роботу зупинено: {note}."
            break
        res = await provider.call(system, contents, agent.tools, "AUTO", trace, stream_cb, loop_deadline, pinned=pinned)
        if res.fallback_from:
            pinned = res.model
        fallback |= res.fallback_from is not None
        models.append(res.model)
        turn = res.turn
        steps += 1
        tin += turn.input_tokens
        tout += turn.output_tokens
        contents.append({**turn.content, "_model": res.model})
        if not turn.calls:
            answer, stop = turn.text, "final"
            break
        parts = []
        for c in turn.calls[: lim.get("max_calls_per_step", 4)]:
            r = await asyncio.to_thread(agent.ex.call, c.name, c.args, ctx)
            calls_log.append({"name": c.name, "args": c.args, "error": r.get("error") if isinstance(r, dict) else None})
            parts.append(fn_response_part(c, r))
        for c in turn.calls[lim.get("max_calls_per_step", 4):]:
            parts.append(fn_response_part(c, {"error": "skipped"}))
        contents.append({"role": "user", "parts": parts})

    answer, guard = agent._guards(answer, calls_log, ctx, stop)
    doc_ids = {d for ev in ctx.evidence for d in ev.get("doc_ids", [])}
    src = " ".join(str(p.get("functionResponse", {}).get("response", "")) for c in contents if c.get("role") == "user"
                   for p in c.get("parts", []))
    facts = {}
    for c in calls_log:
        if "site_code" in (c["args"] or {}) and not c["error"]:
            facts["site_code"] = c["args"]["site_code"]
    session.short.add(question, answer, [c["name"] for c in calls_log], facts)
    session.last_q, session.last_a = question, answer
    return RunResult(answer, stop, steps, tin, tout, calls_log, ctx.trace, models, fallback, doc_ids, src, guard)
