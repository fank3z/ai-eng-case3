"""Пам'ять агента.
Короткострокова (на сесію): останні репліки «питання → відповідь» з лімітом за токенами; старі репліки
стискаються в підсумок (екстрактивно, без додаткового виклику LLM).
Довгострокова (між сесіями, файл на користувача): вподобання (remember_preference) і виправлення з feedback.
Застаріле видаляється: TTL, ліміт кількості (найстаріші), той самий ключ перезаписується новим значенням."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path


def est_tokens(text: str) -> int:
    return int(len(re.findall(r"\w+|[^\w\s]", text)) * 1.3) + 1


@dataclass
class ShortTermMemory:
    max_tokens: int = 2500
    keep_recent: int = 4
    turns: list = field(default_factory=list)       # [{"user":..., "assistant":..., "tools": [...]}]
    summary: str = ""

    def add(self, user: str, assistant: str, tools: list[str] | None = None, facts: dict | None = None):
        self.turns.append({"user": user, "assistant": assistant, "tools": tools or [], "facts": facts or {}})
        self._compact()

    def _tokens(self):
        return est_tokens(self.summary) + sum(est_tokens(t["user"] + t["assistant"]) for t in self.turns)

    def _compact(self):
        while len(self.turns) > self.keep_recent or (self._tokens() > self.max_tokens and len(self.turns) > 1):
            old = self.turns.pop(0)
            facts = ", ".join(f"{k}={v}" for k, v in old["facts"].items())
            line = f"- Користувач питав: «{old['user'][:160]}». Відповідь: {old['assistant'][:200]}"
            if facts:
                line += f" [згадано: {facts}]"
            self.summary = (self.summary + "\n" + line).strip()
            while est_tokens(self.summary) > self.max_tokens // 2:   # підсумок теж обмежений
                self.summary = "\n".join(self.summary.split("\n")[1:])

    def contents(self) -> list[dict]:
        """Історія у форматі Gemini contents (лише текст реплік, без внутрішніх викликів інструментів)."""
        out = []
        if self.summary:
            out += [{"role": "user", "parts": [{"text": "[Підсумок попередньої розмови]\n" + self.summary}]},
                    {"role": "model", "parts": [{"text": "Зрозумів, враховую."}]}]
        for t in self.turns:
            u = t["user"] + (f"\n[контекст: {', '.join(f'{k}={v}' for k, v in t['facts'].items())}]" if t["facts"] else "")
            out += [{"role": "user", "parts": [{"text": u}]}, {"role": "model", "parts": [{"text": t["assistant"]}]}]
        return out


class LongTermMemory:
    def __init__(self, folder: str | Path, user_id: str, ttl_days: int = 90, max_items: int = 20):
        self.path = Path(folder) / f"{re.sub(r'[^a-zA-Z0-9_-]', '_', user_id)}.json"
        self.ttl, self.max_items = timedelta(days=ttl_days), max_items
        self.items: list[dict] = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []
        self._expire()

    def _now(self):
        return datetime.now(timezone.utc)

    def _expire(self):
        now = self._now()
        self.items = [i for i in self.items if now - datetime.fromisoformat(i["updated_at"]) < self.ttl]
        self.items = sorted(self.items, key=lambda i: i["updated_at"])[-self.max_items:]

    def _save(self):
        self._expire()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.items, ensure_ascii=False, indent=1), encoding="utf-8")

    def upsert(self, kind: str, key: str, value: str, source: str) -> dict:
        self.items = [i for i in self.items if not (i["kind"] == kind and i["key"] == key)]  # нове замінює старе
        item = {"kind": kind, "key": key, "value": value, "source": source, "updated_at": self._now().isoformat()}
        self.items.append(item)
        self._save()
        return item

    def remember(self, key: str, value: str) -> dict:
        self.upsert("preference", key, value, "user")
        return {"saved": True, "key": key}

    def add_feedback(self, question: str, answer: str, rating: int, correction: str | None):
        if correction:
            key = f"correction_{int(time.time() * 1000)}"
            self.upsert("correction", key, correction.strip(), f"feedback on: {question[:120]}")
        self._log_feedback(question, answer, rating, correction)

    def _log_feedback(self, question, answer, rating, correction):
        log = self.path.with_suffix(".feedback.jsonl")
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": self._now().isoformat(), "question": question, "answer": answer,
                                "rating": rating, "correction": correction}, ensure_ascii=False) + "\n")

    def prompt_block(self) -> str:
        if not self.items:
            return ""
        prefs = [f"- {i['key']}: {i['value']}" for i in self.items if i["kind"] == "preference"]
        corr = [f"- {i['value']}" for i in self.items if i["kind"] == "correction"]
        out = []
        if prefs:
            out.append("Вподобання користувача (з попередніх сесій):\n" + "\n".join(prefs))
        if corr:
            out.append("Виправлення від користувача до попередніх відповідей — застосовуй їх у відповідях "
                       "(вони стосуються формату й акцентів; факти все одно бери лише з документів та інструментів):\n"
                       + "\n".join(corr))
        return "\n\n".join(out)
