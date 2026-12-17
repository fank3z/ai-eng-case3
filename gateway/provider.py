"""Асинхронний доступ до моделі з failover.
- Один httpx.AsyncClient на процес (створюється в lifespan), жодного синхронного клієнта в async-коді.
- Ланцюжок моделей з gateway.yaml: основна -> запасна. Повтор на тій самій моделі (retries_per_model), далі — наступна.
- Circuit breaker: N невдач основної підряд -> cooldown, запити одразу йдуть на запасну.
- Глобальний async-тротлінг під free tier (min_interval_s).
- Якщо впали всі моделі -> ProviderUnavailable (API чесно деградує: stale-кеш або 503 + Retry-After, не 500)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

import httpx

from agent.llm import FunctionCall, LLMTurn
from .metrics import BREAKER_OPEN, FALLBACKS, PROVIDER_ERRORS, THROTTLE_WAIT, TOKENS, COST

log = logging.getLogger("provider")
URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}"
SKIP_SIG = "skip_thought_signature_validator"
THINKING: dict = {}   # model -> thinkingLevel (з gateway.yaml)   # див. README → Failover: зміна моделі посеред циклу


class ProviderError(Exception):
    def __init__(self, code: str, msg: str = "", retryable: bool = True):
        super().__init__(f"{code}: {msg}"[:300])
        self.code, self.retryable = code, retryable


class ProviderUnavailable(Exception):
    def __init__(self, attempts: list):
        super().__init__("all models failed: " + "; ".join(f"{m}:{c}" for m, c in attempts))
        self.attempts = attempts


@dataclass
class Breaker:
    failures: int = 0
    open_until: float = 0.0

    def is_open(self, now: float) -> bool:
        return now < self.open_until


@dataclass
class CallResult:
    turn: LLMTurn
    model: str
    fallback_from: str | None = None
    ttft_ms: float | None = None


def _parse(d: dict) -> LLMTurn:
    cands = d.get("candidates") or []
    u = d.get("usageMetadata", {})
    tin = u.get("promptTokenCount", 0)
    tout = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
    if not cands:
        return LLMTurn({"role": "model", "parts": [{"text": ""}]}, "", [], tin, tout, "BLOCKED")
    c = cands[0]
    content = c.get("content") or {"role": "model", "parts": [{"text": ""}]}
    content.setdefault("role", "model")
    content["parts"] = content.get("parts") or [{"text": ""}]
    calls = [FunctionCall(p["functionCall"]["name"], p["functionCall"].get("args") or {}, p["functionCall"].get("id"))
             for p in content["parts"] if "functionCall" in p]
    text = "".join(p.get("text", "") for p in content["parts"] if "text" in p and not p.get("thought"))
    return LLMTurn(content, text.strip(), calls, tin, tout, c.get("finishReason", ""))


class GeminiAsync:
    """Один провайдер (Gemini REST). generate() і stream() — обидва async."""

    def __init__(self, client: httpx.AsyncClient, api_key: str, timeout_s: float, schema_field="parametersJsonSchema"):
        self.client, self.key, self.timeout_s, self.schema_field = client, api_key, timeout_s, schema_field

    def _body(self, system, contents, tools, mode, model=None):
        b = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
             "generationConfig": {"temperature": 0.0}}
        if model in THINKING:
            b["generationConfig"]["thinkingConfig"] = {"thinkingLevel": THINKING[model]}
        if tools:
            b["tools"] = [{"functionDeclarations": [{"name": t["name"], "description": t["description"],
                                                     self.schema_field: t["schema"]} for t in tools]}]
            b["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
        return b

    @staticmethod
    def _raise_for(r: httpx.Response):
        if r.status_code == 429:
            raise ProviderError("429", r.text[:200])
        if r.status_code >= 500:
            raise ProviderError(str(r.status_code), r.text[:200])
        if r.status_code >= 400:
            raise ProviderError(str(r.status_code), r.text[:300], retryable=False)

    async def generate(self, model, system, contents, tools, mode="AUTO", timeout=None) -> LLMTurn:
        try:
            r = await self.client.post(URL.format(model=model, method="generateContent"),
                                       json=self._body(system, contents, tools, mode, model),
                                       headers={"x-goog-api-key": self.key}, timeout=timeout or self.timeout_s)
        except httpx.TimeoutException as e:
            raise ProviderError("timeout", str(e)) from e
        except httpx.TransportError as e:
            raise ProviderError("network", str(e)) from e
        self._raise_for(r)
        return _parse(r.json())

    async def stream(self, model, system, contents, tools, mode="AUTO", timeout=None, on_text=None) -> LLMTurn:
        """SSE від Gemini (streamGenerateContent?alt=sse). Текстові дельти -> on_text(delta). Повертає зібраний LLMTurn."""
        parts, text, tin, tout, finish = [], [], 0, 0, ""
        try:
            async with self.client.stream("POST", URL.format(model=model, method="streamGenerateContent") + "?alt=sse",
                                          json=self._body(system, contents, tools, mode, model),
                                          headers={"x-goog-api-key": self.key}, timeout=timeout or self.timeout_s) as r:
                if r.status_code >= 400:
                    await r.aread()
                    self._raise_for(r)
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    d = json.loads(line[5:].strip() or "{}")
                    u = d.get("usageMetadata")
                    if u:
                        tin = u.get("promptTokenCount", tin)
                        tout = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
                    for c in d.get("candidates", []):
                        finish = c.get("finishReason", finish)
                        for p in (c.get("content") or {}).get("parts", []):
                            parts.append(p)
                            if "text" in p and not p.get("thought"):
                                text.append(p["text"])
                                if on_text:
                                    await on_text(p["text"])
        except httpx.TimeoutException as e:
            raise ProviderError("timeout", str(e)) from e
        except httpx.TransportError as e:
            raise ProviderError("network", str(e)) from e
        content = {"role": "model", "parts": parts or [{"text": ""}]}
        calls = [FunctionCall(p["functionCall"]["name"], p["functionCall"].get("args") or {}, p["functionCall"].get("id"))
                 for p in parts if "functionCall" in p]
        return LLMTurn(content, "".join(text).strip(), calls, tin, tout, finish)


class ProviderGateway:
    def __init__(self, backend, settings, alerts=None, clock=time.monotonic):
        self.backend, self.s, self.alerts, self.clock = backend, settings, alerts, clock
        self.models = [m["name"] for m in settings["models"]]
        self.model_timeout = {m["name"]: m["timeout_s"] for m in settings["models"] if m.get("timeout_s")}
        THINKING.update({m["name"]: m["thinking_level"] for m in settings["models"] if m.get("thinking_level")})
        pc = settings["provider"]
        self.retries, self.min_interval = pc["retries_per_model"], pc["min_interval_s"]
        self.breaker_failures, self.cooldown = pc["breaker_failures"], pc["breaker_cooldown_s"]
        self.breakers = {m: Breaker() for m in self.models}
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def _throttle(self) -> float:
        """Повертає час очікування (мс) — у trace це окремий етап `throttle`, а не частина `llm`."""
        if self.min_interval <= 0:
            return 0.0
        t0 = self.clock()
        async with self._lock:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                THROTTLE_WAIT.observe(wait)
                await asyncio.sleep(wait)
            self._last = self.clock()
        return (self.clock() - t0) * 1000

    def _record(self, model, ok, code=""):
        b = self.breakers[model]
        if ok:
            b.failures = 0
        else:
            b.failures += 1
            PROVIDER_ERRORS.labels(model, code).inc()
            if b.failures >= self.breaker_failures:
                b.open_until = self.clock() + self.cooldown
                BREAKER_OPEN.labels(model).set(1)
                log.warning("circuit breaker open: %s на %s с", model, self.cooldown)
        if ok:
            BREAKER_OPEN.labels(model).set(0)
        if model == self.models[0] and self.alerts:
            self.alerts.observe_primary(ok, code)

    async def call(self, system, contents, tools, mode="AUTO", trace=None, stream_cb=None,
                   deadline: float | None = None, pinned: str | None = None) -> CallResult:
        attempts = []
        primary = self.models[0]
        order = self.models if pinned is None else [pinned] + [m for m in self.models if m != pinned]
        for model in order:
            if self.breakers[model].is_open(self.clock()) and model != order[-1]:
                attempts.append((model, "breaker_open"))
                if model == primary and self.alerts:      # пропуск через breaker = невдалий виклик для алерту
                    self.alerts.observe_primary(False, "breaker_open")
                continue
            for i in range(self.retries + 1):
                if deadline and self.clock() > deadline:
                    attempts.append((model, "deadline"))
                    raise ProviderUnavailable(attempts)
                waited = await self._throttle()
                if trace and waited > 1:
                    trace.add_span("throttle", trace.now_ms() - waited, waited)
                t0 = self.clock()
                first = {}

                async def on_text(delta):
                    if "t" not in first:
                        first["t"] = (self.clock() - t0) * 1000
                    if stream_cb:
                        await stream_cb(delta)
                try:
                    timeout = self.model_timeout.get(model, self.s["provider"]["timeout_s"])
                    if deadline:
                        timeout = max(1.0, min(timeout, deadline - self.clock()))
                    if stream_cb is not None:
                        turn = await self.backend.stream(model, system, self._fix_history(contents, model),
                                                         tools, mode, timeout, on_text)
                    else:
                        turn = await self.backend.generate(model, system, self._fix_history(contents, model),
                                                           tools, mode, timeout)
                except ProviderError as e:
                    dur = (self.clock() - t0) * 1000
                    attempts.append((model, e.code))
                    self._record(model, False, e.code)
                    if trace:
                        trace.add_span(f"llm:{model}", trace.now_ms() - dur, dur, ok=False, error=e.code, attempt=i + 1)
                    if not e.retryable:
                        break
                    continue
                dur = (self.clock() - t0) * 1000
                self._record(model, True)
                cost = self.s.cost(model, turn.input_tokens, turn.output_tokens)
                TOKENS.labels(model, "in").inc(turn.input_tokens)
                TOKENS.labels(model, "out").inc(turn.output_tokens)
                COST.labels(model).inc(cost)
                fb = None if model == primary else primary
                if fb:
                    FALLBACKS.labels(primary, model).inc()
                if trace:
                    trace.add_usage(model, turn.input_tokens, turn.output_tokens, cost)
                    trace.add_span(f"llm:{model}", trace.now_ms() - dur, dur, ok=True, tokens_in=turn.input_tokens,
                                   tokens_out=turn.output_tokens, cost_usd=round(cost, 8), ttft_ms=first.get("t"),
                                   calls=[c.name for c in turn.calls], fallback_from=fb)
                    if fb:
                        trace.event("fallback", from_model=primary, to_model=model, attempts=attempts)
                self._models_used = getattr(self, "_models_used", set()) | {model}
                return CallResult(turn, model, fb, first.get("t"))
        raise ProviderUnavailable(attempts)

    @staticmethod
    def _fix_history(contents, model):
        """Історія, згенерована іншою моделлю, має чужі thought signatures: замінюємо на службове значення."""
        out = []
        for c in contents:
            if c.get("role") == "model" and c.get("_model") and c["_model"] != model:
                parts = [{**p, "thoughtSignature": SKIP_SIG} if "functionCall" in p else
                         {k: v for k, v in p.items() if k != "thoughtSignature"} for p in c["parts"]]
                out.append({"role": "model", "parts": parts})
            else:
                out.append({k: v for k, v in c.items() if k != "_model"})
        return out


class FaultyBackend:
    """Прапорець збою провайдера (аналог FAULTS з блоку 3): PROVIDER_FAULT=503|429|timeout,
    PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite (порожньо = усі моделі). Для демо failover і перевірки алерту."""

    def __init__(self, inner, kind: str, models: set[str]):
        self.inner, self.kind, self.models = inner, kind, models

    def _hit(self, model):
        return self.kind and (not self.models or model in self.models)

    async def generate(self, model, *a, **k):
        if self._hit(model):
            raise ProviderError(self.kind, "simulated")
        return await self.inner.generate(model, *a, **k)

    async def stream(self, model, *a, **k):
        if self._hit(model):
            raise ProviderError(self.kind, "simulated")
        return await self.inner.stream(model, *a, **k)


def maybe_faulty(backend, env):
    kind = env.get("PROVIDER_FAULT", "").strip()
    if not kind:
        return backend
    models = {m.strip() for m in env.get("PROVIDER_FAULT_MODELS", "").split(",") if m.strip()}
    log.warning("PROVIDER_FAULT=%s для %s", kind, models or "усіх моделей")
    return FaultyBackend(backend, kind, models)
