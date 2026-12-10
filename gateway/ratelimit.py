"""Rate limiting і бюджет на API-ключ у Redis.
Запити: фіксоване вікно, INCR і EXPIRE в одній транзакції (MULTI/EXEC) -> 429 + Retry-After.
Токени: денний бюджет на ключ (INCRBY + EXPIRE в одній транзакції після відповіді; перевірка — до запиту)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass
class LimitResult:
    allowed: bool
    reason: str = ""
    retry_after: int = 0
    used: int = 0
    limit: int = 0


async def check_rate(redis, key_id: str, rpm: int, window_s: int, now: float | None = None) -> LimitResult:
    now = now or time.time()
    win = int(now // window_s)
    k = f"rl:{key_id}:{win}"
    async with redis.pipeline(transaction=True) as p:
        p.incr(k)
        p.expire(k, window_s + 1)
        count, _ = await p.execute()
    if count > rpm:
        return LimitResult(False, "rate_limit", int(window_s - (now % window_s)) + 1, count, rpm)
    return LimitResult(True, used=count, limit=rpm)


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d")


def _to_midnight(now: float) -> int:
    return 86400 - int(now % 86400)


async def check_budget(redis, key_id: str, daily_tokens: int, now: float | None = None) -> LimitResult:
    now = now or time.time()
    used = int(await redis.get(f"budget:{key_id}:{_day(now)}") or 0)
    if used >= daily_tokens:
        return LimitResult(False, "token_budget", _to_midnight(now), used, daily_tokens)
    return LimitResult(True, used=used, limit=daily_tokens)


async def add_tokens(redis, key_id: str, tokens: int, now: float | None = None) -> int:
    now = now or time.time()
    k = f"budget:{key_id}:{_day(now)}"
    async with redis.pipeline(transaction=True) as p:
        p.incrby(k, int(tokens))
        p.expire(k, _to_midnight(now) + 3600)
        used, _ = await p.execute()
    return int(used)
