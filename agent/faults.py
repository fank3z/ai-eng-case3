"""Ін'єкція збоїв інструментів для тестів: FAULTS=timeout,503,429,schema,drop  FAULT_TOOLS=search_docs,get_site_info
FAULT_TIMES=N — скільки перших спроб ламаються (за замовчуванням усі)."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field


class TransientToolError(Exception):
    def __init__(self, status: int, msg: str = ""):
        super().__init__(f"HTTP {status} {msg}".strip())
        self.status = status


class ConnectionDropped(Exception):
    """Дія виконалась, але відповідь загубилась (обрив зв'язку)."""


@dataclass
class FaultConfig:
    kinds: set = field(default_factory=set)
    tools: set = field(default_factory=set)     # порожньо = усі
    times: int = 10**6
    _count: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None):
        env = env if env is not None else os.environ
        kinds = {k.strip() for k in env.get("FAULTS", "").split(",") if k.strip()}
        tools = {t.strip() for t in env.get("FAULT_TOOLS", "").split(",") if t.strip()}
        return cls(kinds, tools, int(env.get("FAULT_TIMES", 10**6)))

    @classmethod
    def from_dict(cls, d: dict | None):
        d = d or {}
        return cls(set(d.get("kinds", [])), set(d.get("tools", [])), int(d.get("times", 10**6)))

    def active(self, tool: str) -> set:
        if not self.kinds or (self.tools and tool not in self.tools):
            return set()
        n = self._count.get(tool, 0)
        self._count[tool] = n + 1
        return self.kinds if n < self.times else set()


def before_call(kinds: set, timeout_s: float):
    """Збої, що стаються до виконання інструмента."""
    if "timeout" in kinds:
        time.sleep(timeout_s + 0.2)       # «завислий» сервіс: відповідь так і не приходить
        raise TimeoutError("simulated hang")
    if "503" in kinds:
        raise TransientToolError(503, "Service Unavailable")
    if "429" in kinds:
        raise TransientToolError(429, "Too Many Requests")


def after_call(kinds: set, result):
    """Збої після виконання: зміна формату API або обрив зв'язку."""
    if "drop" in kinds:
        raise ConnectionDropped("з'єднання обірвалось після виконання запиту")
    if "schema" in kinds and isinstance(result, dict) and result:
        # API «без попередження» перейменував перше поле і прибрав друге
        keys = list(result)
        mutated = {f"{keys[0]}_v2": result[keys[0]]}
        mutated.update({k: v for k, v in result.items() if k not in keys[:2]})
        return mutated
    return result
