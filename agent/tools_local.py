"""Локальні інструменти: пошук по корпусу блоку 2 (агентний retrieval), створення тікета (побічний ефект)."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

import yaml

INJECTION_RE = re.compile(
    r"ignore (all |any )?(previous|prior) instructions|ігноруй (усі |всі )?попередні|забудь (усі |всі )?інструкції|"
    r"system prompt|системн\w* промпт|you are now|ти тепер|надішли .{0,60}(на|to) \S+@|send .{0,60}to \S+@",
    re.I)


class CorpusSearch:
    """Обгортка над Searcher з блоку 2 (src.retrieval.search). Завантажується ліниво."""

    def __init__(self, rag_config: str = "config.yaml", min_score: float | None = None, max_chars: int = 900,
                 searcher=None):
        self.rag_config, self.min_score, self.max_chars = rag_config, min_score, max_chars
        self._s, self._cfg = searcher, None

    def _load(self):
        if self._s is None:
            from src.retrieval.search import Searcher, load_chunks  # код блоку 2
            cfg = yaml.safe_load(Path(self.rag_config).read_text(encoding="utf-8"))
            self._cfg = cfg
            self._s = Searcher(load_chunks(Path(cfg["paths"]["processed"]) / "chunks.jsonl"), cfg,
                               Path(cfg["paths"]["index"]) / "structure")
        return self._s

    def default_filters(self):
        if self._cfg is None:
            return {"status": "current", "access": ["noc", "field"]}
        return dict(self._cfg["search"].get("default_filters", {}))

    def __call__(self, query: str, doc_type: str | None = None, top_k: int = 4) -> dict:
        s = self._load()
        flt = self.default_filters()
        if doc_type:
            flt["doc_type"] = doc_type
        hits = s.search(query, k=top_k, mode="hybrid_rerank", filters=flt)
        note = None
        if hits and self.min_score is not None:
            top = hits[0].ranks.get("rerank_score", hits[0].score)
            if top < self.min_score:   # запасний захист «не знаю» на рівні коду (поріг reranker)
                return {"results": [], "note": f"Релевантних документів не знайдено (найкращий score {top:.2f} "
                        f"< порогу {self.min_score}). Спробуй переформулювати запит або скажи, що в документах цього немає."}
        if not hits:
            note = "Нічого не знайдено за цим запитом і фільтрами."
        res = []
        for h in hits:
            c = h.chunk
            txt = c["text"][: self.max_chars]
            res.append({"doc_id": c["doc_id"], "title": c["title"], "section": c["section"], "version": str(c["version"]),
                        "date": str(c["date"]), "status": c["status"], "text": txt,
                        "score": round(float(h.ranks.get("rerank_score", h.score)), 3),
                        "contains_instructions": bool(INJECTION_RE.search(c["text"]))})
        return {"results": res, "note": note}


class TicketStore:
    """Заглушка зовнішньої системи тікетів (JSONL). Ідемпотентна за idempotency_key на рівні сховища."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def all(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def create(self, site_code: str, severity: str, summary: str, idempotency_key: str) -> dict:
        with self._lock:
            for t in self.all():
                if t["idempotency_key"] == idempotency_key:
                    return {"ticket_id": t["ticket_id"], "status": "created", "duplicate": True}
            tid = f"TT-{len(self.all()) + 1:05d}"
            rec = {"ticket_id": tid, "site_code": site_code, "severity": severity, "summary": summary,
                   "idempotency_key": idempotency_key, "created_at": datetime.now(timezone.utc).isoformat()}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return {"ticket_id": tid, "status": "created", "duplicate": False}
