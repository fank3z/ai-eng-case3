"""LLM з tool calling: Gemini (REST generateContent + functionDeclarations) і ScriptedLLM для детермінованих тестів."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("llm")


class LLMError(Exception):
    pass


@dataclass
class FunctionCall:
    name: str
    args: dict
    id: str | None = None


@dataclass
class LLMTurn:
    content: dict                     # сирий content моделі (зберігається в історії як є, зі thought signatures)
    text: str
    calls: list[FunctionCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str = ""


def fn_response_part(call: FunctionCall, result: dict) -> dict:
    part = {"functionResponse": {"name": call.name, "response": result}}
    if call.id:
        part["functionResponse"]["id"] = call.id
    return part


class GeminiChat:
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    _last = 0.0

    def __init__(self, model: str, temperature: float = 0.0, min_interval_s: float = 7.0, timeout_s: float = 60,
                 max_retries: int = 4, backoff_s: float = 8.0, schema_field: str = "parametersJsonSchema"):
        self.model, self.temperature = model, temperature
        self.min_interval_s, self.timeout_s, self.max_retries, self.backoff_s = min_interval_s, timeout_s, max_retries, backoff_s
        self.schema_field = schema_field

    @staticmethod
    def available() -> bool:
        k = os.getenv("GEMINI_API_KEY", "")
        return bool(k) and k != "your_key_here"

    def declarations(self, tools: list[dict]) -> list[dict]:
        return [{"name": t["name"], "description": t["description"], self.schema_field: t["schema"]} for t in tools]

    def generate(self, system: str, contents: list[dict], tools: list[dict], tool_mode: str = "AUTO",
                 deadline: float | None = None) -> LLMTurn:
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                "generationConfig": {"temperature": self.temperature}}
        if tools:
            body["tools"] = [{"functionDeclarations": self.declarations(tools)}]
            body["toolConfig"] = {"functionCallingConfig": {"mode": tool_mode}}
        last = None
        for attempt in range(1, self.max_retries + 1):
            wait = self.min_interval_s - (time.monotonic() - GeminiChat._last)
            if wait > 0:
                time.sleep(wait)
            GeminiChat._last = time.monotonic()
            timeout = self.timeout_s
            if deadline is not None:
                timeout = max(1.0, min(timeout, deadline - time.monotonic()))
            try:
                r = httpx.post(self.URL.format(model=self.model), json=body, timeout=timeout,
                               headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
                if r.status_code == 429 or r.status_code >= 500:
                    raise LLMError(f"HTTP {r.status_code}: {r.text[:200]}")
                if r.status_code >= 400:
                    raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:600]}")
                return self._parse(r.json())
            except (httpx.TimeoutException, httpx.TransportError, LLMError) as e:
                last = e
                if attempt == self.max_retries or (deadline and time.monotonic() > deadline):
                    break
                w = self.backoff_s * 2 ** (attempt - 1)
                log.warning("%s: %s — retry %d/%d через %.0fs", self.model, str(e)[:120], attempt, self.max_retries, w)
                time.sleep(w)
        raise LLMError(f"LLM недоступна: {last}")

    @staticmethod
    def _parse(d: dict) -> LLMTurn:
        cands = d.get("candidates") or []
        u = d.get("usageMetadata", {})
        tin, tout = u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
        if not cands:
            return LLMTurn({"role": "model", "parts": [{"text": ""}]}, "", [], tin, tout,
                           "BLOCKED:" + json.dumps(d.get("promptFeedback", {}))[:100])
        c = cands[0]
        content = c.get("content") or {"role": "model", "parts": []}
        content.setdefault("role", "model")
        if not content.get("parts"):
            content["parts"] = [{"text": ""}]
        parts = content["parts"]
        calls = [FunctionCall(p["functionCall"]["name"], p["functionCall"].get("args") or {}, p["functionCall"].get("id"))
                 for p in parts if "functionCall" in p]
        text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
        return LLMTurn(content, text.strip(), calls, tin, tout, c.get("finishReason", ""))


class ScriptedLLM:
    """Детермінована «модель» для тестів: policy(contents, tool_mode) -> ("call", name, args) | ("text", str)."""

    def __init__(self, policy):
        self.policy = policy
        self.calls = 0

    def generate(self, system, contents, tools, tool_mode="AUTO", deadline=None) -> LLMTurn:
        self.calls += 1
        out = self.policy(system, contents, tool_mode)
        if out[0] == "call":
            items = out[1] if isinstance(out[1], list) else [(out[1], out[2])]
            parts = [{"functionCall": {"name": n, "args": a}} for n, a in items]
            return LLMTurn({"role": "model", "parts": parts}, "", [FunctionCall(n, a) for n, a in items], 100, 20)
        return LLMTurn({"role": "model", "parts": [{"text": out[1]}]}, out[1], [], 100, 20)
