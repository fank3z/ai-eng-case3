"""Алерт provider_degraded: частка невдалих викликів основної моделі (5xx / 429 / timeout) за вікно.
Дія при спрацюванні: запис у logs/alerts.jsonl, WARNING у лог, POST у ALERT_WEBHOOK_URL (Teams/Slack incoming webhook)."""
from __future__ import annotations

import json
import logging
import time
from collections import deque
from pathlib import Path

from .metrics import ALERTS

log = logging.getLogger("alerts")

RUNBOOK = ("1) status.cloud.google.com / AI Studio rate-limit: це 503 high demand чи 429 квоти? "
           "2) 429 квоти -> зменшити трафік (rate_limit.default_rpm) або перейти на paid tier; "
           "3) 503 > 30 хв -> зробити запасну модель основною (gateway.yaml: models) і повідомити користувачів у #noc-ai; "
           "4) перевірити /metrics: provider_fallback_total, degraded_responses_total.")


class AlertManager:
    def __init__(self, cfg: dict, log_dir: Path, notifier=None, clock=time.time):
        self.cfg, self.clock, self.notifier = cfg, clock, notifier
        self.path = Path(log_dir) / "alerts.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.calls: deque = deque()          # (ts, ok)
        self.last_fired = -1e18
        self.fired: list[dict] = []

    def observe_primary(self, ok: bool, code: str = "") -> dict | None:
        c, now = self.cfg, self.clock()
        self.calls.append((now, ok))
        while self.calls and self.calls[0][0] < now - c["window_s"]:
            self.calls.popleft()
        n = len(self.calls)
        bad = sum(1 for _, x in self.calls if not x)
        if n >= c["min_calls"] and bad / n >= c["threshold"] and now - self.last_fired >= c["cooldown_s"]:
            self.last_fired = now
            alert = {"alert": "provider_degraded", "severity": "page", "at": now, "window_s": c["window_s"],
                     "calls": n, "failed": bad, "failure_ratio": round(bad / n, 2), "last_code": code,
                     "to": "on-call інженер NOC-AI (Teams-канал #noc-ai-alerts)", "runbook": RUNBOOK}
            self.fired.append(alert)
            ALERTS.labels("provider_degraded").inc()
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(alert, ensure_ascii=False) + "\n")
            log.warning("ALERT provider_degraded: %s/%s невдалих викликів основної моделі за %s с", bad, n, c["window_s"])
            if self.notifier:
                self.notifier(alert)
            return alert
        return None
