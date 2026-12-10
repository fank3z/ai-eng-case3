"""Налаштування: gateway.yaml + змінні середовища (.env)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ApiKey:
    key: str
    client: str
    rpm: int
    daily_tokens: int
    role: str = "noc"


@dataclass
class Settings:
    raw: dict
    api_keys: dict = field(default_factory=dict)
    redis_url: str = "redis://localhost:6379/0"
    gemini_key: str = ""
    alert_webhook: str = ""
    log_dir: Path = Path("logs")
    agent_config: str = "agent_config.yaml"

    def __getitem__(self, k):
        return self.raw[k]

    def price(self, model: str) -> dict:
        return self.raw["pricing_usd_per_1m"].get(model, {"input": 0.0, "output": 0.0})

    def cost(self, model: str, tin: int, tout: int) -> float:
        p = self.price(model)
        return (tin * p["input"] + tout * p["output"]) / 1e6


def load_settings(path: str = "gateway.yaml", env=None) -> Settings:
    env = env if env is not None else os.environ
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    rl = raw["rate_limit"]
    keys = {}
    # API_KEYS='{"dev-key-1": {"client": "noc-ui", "rpm": 20, "daily_tokens": 200000}}'
    for k, v in json.loads(env.get("API_KEYS", "{}") or "{}").items():
        keys[k] = ApiKey(k, v.get("client", k[:6]), int(v.get("rpm", rl["default_rpm"])),
                         int(v.get("daily_tokens", rl["default_daily_tokens"])), v.get("role", "noc"))
    return Settings(raw, keys, env.get("REDIS_URL", "redis://localhost:6379/0"), env.get("GEMINI_API_KEY", ""),
                    env.get("ALERT_WEBHOOK_URL", ""), Path(env.get("LOG_DIR", "logs")),
                    env.get("AGENT_CONFIG", "agent_config.yaml"))
