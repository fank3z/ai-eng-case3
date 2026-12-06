"""Цикл агента з лімітами: кроки, бюджет токенів, таймаут запиту, таймаут інструментів (в Executor).
Причина зупинки (stop_reason) і всі події пишуться в trace."""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .executor import CallContext, Executor
from .llm import FunctionCall, LLMError, fn_response_part
from .memory import LongTermMemory, ShortTermMemory

REFUSAL_RE = re.compile(r"немає|не знайш|не знайдено|не вдалося|недоступн|не можу|відсутн", re.I)
NO_INFO = "У доступних документах і системах відповіді на це питання немає."


@dataclass
class AgentResult:
    answer: str
    stop_reason: str
    steps: int
    input_tokens: int
    output_tokens: int
    tool_calls: list = field(default_factory=list)        # [{"name","args","result_error"}]
    trace: list = field(default_factory=list)
    latency_s: float = 0.0
    guard: str | None = None


@dataclass
class Session:
    user_id: str
    short: ShortTermMemory
    long: LongTermMemory
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    last_q: str = ""
    last_a: str = ""


def load_system_prompt(version: str, folder: Path = Path("prompts/agent")) -> str:
    raw = (folder / f"system_{version}.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", raw, re.S)
    if not m or f"version: {version}" not in m.group(1):
        raise ValueError(f"system_{version}.md: version не збігається")
    return raw[m.end():].strip()


class Agent:
    def __init__(self, llm, executor: Executor, tool_decls: list[dict], system_prompt: str, limits: dict,
                 prompt_version: str = "v1"):
        self.llm, self.ex, self.tools, self.base_prompt, self.lim = llm, executor, tool_decls, system_prompt, limits
        self.prompt_version = prompt_version

    def _system(self, s: Session) -> str:
        mem = s.long.prompt_block()
        return self.base_prompt + (f"\n\n## Пам'ять\n{mem}" if mem else "")

    def ask(self, s: Session, user_text: str) -> AgentResult:
        t0 = time.monotonic()
        deadline = t0 + self.lim["request_timeout_s"]
        ctx = CallContext(session_id=s.id, user_text=user_text)
        contents = s.short.contents() + [{"role": "user", "parts": [{"text": user_text}]}]
        system = self._system(s)
        steps = tin = tout = 0
        calls_log: list[dict] = []
        answer, stop = "", None
        ctx.trace.append({"event": "start", "prompt_version": self.prompt_version, "user": user_text[:300]})

        while True:
            reason = None
            if steps >= self.lim["max_steps"]:
                reason = "max_steps"
            elif tin + tout >= self.lim["token_budget"] * self.lim.get("finalize_at", 0.85):
                reason = "token_budget"
            elif time.monotonic() > deadline - self.lim.get("finalize_reserve_s", 15):
                reason = "request_timeout"
            if reason:
                stop = reason
                answer = self._finalize(system, contents, reason, ctx, deadline)
                break
            try:
                turn = self.llm.generate(system, contents, self.tools, "AUTO", deadline)
            except LLMError as e:
                stop = "llm_error"
                ctx.trace.append({"event": "llm_error", "error": str(e)[:300]})
                answer = "Модель зараз недоступна, відповісти не вдалося. Спробуйте пізніше."
                break
            steps += 1
            tin += turn.input_tokens; tout += turn.output_tokens
            contents.append(turn.content)
            ctx.trace.append({"event": "llm", "step": steps, "in": turn.input_tokens, "out": turn.output_tokens,
                              "calls": [c.name for c in turn.calls], "finish": turn.finish_reason})
            if not turn.calls:
                if not turn.text and "MALFORMED" in (turn.finish_reason or ""):
                    contents.append({"role": "user", "parts": [{"text": "Попередній виклик інструмента був некоректний. "
                                     "Повтори виклик з правильними аргументами або відповідай текстом."}]})
                    continue
                answer, stop = turn.text, "final"
                break
            parts = []
            for c in turn.calls[: self.lim.get("max_calls_per_step", 4)]:
                res = self.ex.call(c.name, c.args, ctx)
                calls_log.append({"name": c.name, "args": c.args, "error": res.get("error") if isinstance(res, dict) else None})
                parts.append(fn_response_part(c, res))
            for c in turn.calls[self.lim.get("max_calls_per_step", 4):]:
                parts.append(fn_response_part(c, {"error": "skipped", "message": "Забагато викликів за крок."}))
            contents.append({"role": "user", "parts": parts})

        answer, guard = self._guards(answer, calls_log, ctx, stop)
        res = AgentResult(answer, stop, steps, tin, tout, calls_log, ctx.trace, round(time.monotonic() - t0, 2), guard)
        ctx.trace.append({"event": "stop", "stop_reason": stop, "steps": steps, "tokens": tin + tout, "guard": guard})
        facts = {}
        for c in calls_log:
            if "site_code" in (c["args"] or {}) and not c["error"]:
                facts["site_code"] = c["args"]["site_code"]
        s.short.add(user_text, answer, [c["name"] for c in calls_log], facts)
        s.last_q, s.last_a = user_text, answer
        return res

    def _finalize(self, system, contents, reason, ctx, deadline) -> str:
        """Частковий результат при спрацюванні ліміту: один виклик без інструментів."""
        note = {"max_steps": "ліміт кроків", "token_budget": "бюджет токенів", "request_timeout": "ліміт часу"}[reason]
        ctx.trace.append({"event": "limit_reached", "reason": reason})
        msg = (f"СИСТЕМА: досягнуто {note}. Інструменти більше не доступні. Дай частковий результат лише з того, що вже "
               f"знайдено, з джерелами, і прямо скажи, що роботу зупинено через {note} і що саме не перевірено.")
        try:
            turn = self.llm.generate(system, contents + [{"role": "user", "parts": [{"text": msg}]}], self.tools, "NONE",
                                     max(deadline, time.monotonic() + 30))
            if turn.text:
                return turn.text
        except LLMError as e:
            ctx.trace.append({"event": "llm_error", "error": str(e)[:200]})
        docs = sorted({d for ev in ctx.evidence for d in ev.get("doc_ids", [])})
        return (f"Роботу зупинено: {note}. Частковий результат: переглянуто документи {', '.join(docs) or '—'}; "
                "решту не перевірено.")

    def _guards(self, answer: str, calls_log, ctx, stop: str) -> tuple[str, str | None]:
        """Запасний захист на рівні коду (не залежить від того, чи послухалась модель)."""
        if ctx.unavailable and not ctx.evidence and not REFUSAL_RE.search(answer or ""):
            ctx.trace.append({"event": "guard", "type": "unavailable_no_evidence"})
            return (f"Не вдалося отримати дані: сервіс(и) {', '.join(sorted(set(ctx.unavailable)))} зараз недоступні. "
                    "Відповідь без цих даних я не даю. Спробуйте пізніше."), "unavailable_no_evidence"
        searched = any(c["name"] == "search_docs" for c in calls_log)
        # при зупинці на ліміті не підміняємо частковий результат (він уже чесно каже, що роботу зупинено)
        if stop == "final" and searched and not ctx.evidence and not any(c["error"] for c in calls_log) \
                and not REFUSAL_RE.search(answer or ""):
            ctx.trace.append({"event": "guard", "type": "no_evidence"})
            return NO_INFO, "no_evidence"
        if not answer:
            return NO_INFO, "empty_answer"
        return answer, None
