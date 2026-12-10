"""Кеш відповідей у Redis.
Ключ = sha256 від УСЬОГО, від чого залежить відповідь: нормалізоване питання, ланцюжок моделей, версії system-промпту
й описів інструментів, параметри пошуку/оптимізації, хеш корпусу (manifest), роль доступу, версія схеми кешу.
Не кешуються: помилки, деградовані відповіді, відповіді запасної моделі, відповіді з живими даними (MCP: аварії, паспорт
сайту), дії з побічним ефектом і очікуванням підтвердження, сесійні запити (залежать від пам'яті), заблоковані guardrails."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

NO_CACHE_TOOLS = {"get_active_alarms", "get_site_info", "create_ticket", "remember_preference"}


def normalize(q: str) -> str:
    q = unicodedata.normalize("NFC", q).lower().replace("’", "'").replace("ʼ", "'")
    q = re.sub(r"[^\w\s'-]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def corpus_fingerprint(agent_cfg: dict) -> str:
    try:
        rag = agent_cfg["retrieval"]["rag_config"]
        import yaml
        proc = yaml.safe_load(Path(rag).read_text(encoding="utf-8"))["paths"]["processed"]
        m = Path(proc) / "manifest.json"
        docs = json.loads(m.read_text(encoding="utf-8"))["documents"]
        return hashlib.sha256("".join(sorted(d["doc_hash"] for d in docs)).encode()).hexdigest()[:12]
    except Exception:
        return "unknown"


def cache_key(question: str, models: list[str], agent_cfg: dict, role: str, version: int, corpus: str) -> str:
    parts = {"q": normalize(question), "models": models, "system": agent_cfg["prompts"]["system"],
             "tools": agent_cfg["prompts"]["tools"], "opt": agent_cfg.get("optimization"),
             "retrieval": agent_cfg.get("retrieval"), "limits": agent_cfg["limits"]["max_steps"],
             "role": role, "v": version, "corpus": corpus}
    return "cache:" + hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cacheable(run, pending_actions: list, session_id: str | None, degraded: bool) -> tuple[bool, str]:
    if degraded:
        return False, "degraded"
    if run is None:
        return False, "no_result"
    if run.fallback:
        return False, "fallback_model"
    if session_id:
        return False, "session"
    if pending_actions:
        return False, "pending_action"
    if any(c["error"] for c in run.tool_calls):
        return False, "tool_error"
    if run.guard in ("unavailable_no_evidence",):
        return False, "guard"
    used = {c["name"] for c in run.tool_calls}
    if used & NO_CACHE_TOOLS:
        return False, "live_or_side_effect_tool"
    if run.stop_reason != "final":
        return False, f"stop:{run.stop_reason}"
    return True, "ok"


async def get(redis, key: str):
    raw = await redis.get(key)
    return json.loads(raw) if raw else None


async def get_stale(redis, key: str):
    raw = await redis.get(key + ":stale")
    return json.loads(raw) if raw else None


async def put(redis, key: str, value: dict, ttl: int, stale_ttl: int):
    raw = json.dumps(value, ensure_ascii=False)
    async with redis.pipeline(transaction=True) as p:
        p.set(key, raw, ex=ttl)
        p.set(key + ":stale", raw, ex=stale_ttl)
        await p.execute()
