"""Трейсинг: власний JSON-лог зі спільним trace_id (logs/traces.jsonl). Кожен запит = trace з етапами (spans):
guard_input, cache, llm (модель, токени, вартість, TTFT), tool:* (і вкладені search:bm25/vector/rerank), guard_output.
Перед записом усе маскується (mask_obj)."""
from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .pii import mask_obj

_tls = threading.local()   # збирач підетапів пошуку в потоці виконання інструмента


class Trace:
    def __init__(self, endpoint: str, client: str, trace_id: str | None = None):
        self.trace_id = trace_id or uuid.uuid4().hex
        self.endpoint, self.client = endpoint, client
        self.t0 = time.perf_counter()
        self.started_at = time.time()
        self.spans: list[dict] = []
        self.events: list[dict] = []
        self.attrs: dict = {}
        self.tokens_in = self.tokens_out = 0
        self.cost_usd = 0.0
        self._lock = threading.Lock()

    def now_ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def add_span(self, name: str, start_ms: float, dur_ms: float, **attrs):
        with self._lock:
            self.spans.append({"name": name, "start_ms": round(start_ms, 1), "dur_ms": round(dur_ms, 1), **attrs})

    @contextmanager
    def span(self, name: str, **attrs):
        s = self.now_ms()
        rec = dict(attrs)
        try:
            yield rec
        finally:
            self.add_span(name, s, self.now_ms() - s, **rec)

    def event(self, name: str, **attrs):
        with self._lock:
            self.events.append({"at_ms": self.now_ms(), "event": name, **attrs})

    def add_usage(self, model: str, tin: int, tout: int, cost: float):
        with self._lock:
            self.tokens_in += tin
            self.tokens_out += tout
            self.cost_usd += cost

    def stages(self) -> dict:
        """Сума тривалостей за типом етапу (для бенчмарку)."""
        out: dict[str, float] = {}
        for s in self.spans:
            key = s["name"].split(":")[0] if not s["name"].startswith("search:") else s["name"]
            out[key] = round(out.get(key, 0.0) + s["dur_ms"], 1)
        return out

    def to_dict(self) -> dict:
        return {"trace_id": self.trace_id, "endpoint": self.endpoint, "client": self.client,
                "started_at": self.started_at, "duration_ms": self.now_ms(), "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out, "cost_usd": round(self.cost_usd, 8), "attrs": self.attrs,
                "spans": self.spans, "events": self.events, "stages": self.stages()}


class TraceWriter:
    def __init__(self, log_dir: Path):
        self.path = Path(log_dir) / "traces.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, trace: Trace):
        line = json.dumps(mask_obj(trace.to_dict()), ensure_ascii=False)
        try:
            with self._lock, self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:   # trace не має ламати відповідь
            import logging; logging.getLogger("tracing").warning("trace write failed: %s", e)


# --- підетапи пошуку (BM25 / vector / rerank) з потоку інструмента ---
def tls_collector_set(lst):
    _tls.collector = lst


def tls_record(name: str, dur_ms: float):
    c = getattr(_tls, "collector", None)
    if c is not None:
        c.append((name, dur_ms))


def timed_method(obj, attr: str, label: str):
    """Обгортає метод спільного Searcher'а, щоб він писав тривалість у збирач поточного потоку."""
    fn = getattr(obj, attr, None)
    if fn is None or getattr(fn, "_timed", False):
        return

    def wrapper(*a, **k):
        t = time.perf_counter()
        try:
            return fn(*a, **k)
        finally:
            tls_record(label, (time.perf_counter() - t) * 1000)
    wrapper._timed = True
    setattr(obj, attr, wrapper)
