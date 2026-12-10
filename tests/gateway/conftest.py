"""Фікстури API кейсу 4. Модель, Redis, пошук і MCP підміняються через app.dependency_overrides."""
import json as _json
import os
import sys
from pathlib import Path

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE)]
os.chdir(ROOT)

from agent.build import Runtime, load_cfg          # noqa: E402
from gateway.alerts import AlertManager            # noqa: E402
from gateway.provider import ProviderGateway       # noqa: E402
from gw_fakes import API_KEY, LOW_KEY, FakeBackend, GwFakeMcp, GwFakeSearch, default_policy  # noqa: E402


@pytest.fixture
def make_api(tmp_path):
    from gateway.app import create_app, get_provider, get_redis, get_runtime
    from gateway.settings import load_settings

    def _make(policy=default_policy, delay=0.0, rpm=100, daily_tokens=10**7, mutate=None):
        env = {"API_KEYS": _json.dumps({API_KEY: {"client": "noc-test", "rpm": rpm, "daily_tokens": daily_tokens},
                                        LOW_KEY: {"client": "low", "rpm": 3, "daily_tokens": 300}}),
               "LOG_DIR": str(tmp_path / "logs")}
        s = load_settings("gateway.yaml", env)
        s.raw["provider"]["min_interval_s"] = 0
        if mutate:
            mutate(s)
        cfg = load_cfg()
        cfg["tickets_path"] = str(tmp_path / "tickets.jsonl")
        cfg["memory"]["long_term_dir"] = str(tmp_path / "mem")
        cfg["retry"]["backoff_s"] = 0.01
        app = create_app(s, cfg)
        redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        app.state.redis = redis
        backend = FakeBackend(policy, delay)
        alerts = AlertManager(s["alerts"]["provider_degraded"], s.log_dir)
        provider = ProviderGateway(backend, s, alerts)
        rt = Runtime(cfg, search=GwFakeSearch(), mcp=GwFakeMcp())
        app.dependency_overrides[get_provider] = lambda: provider
        app.dependency_overrides[get_runtime] = lambda: rt
        app.dependency_overrides[get_redis] = lambda: redis
        app.state.provider, app.state.runtime = provider, rt
        return app, backend, provider, redis, s, cfg

    return _make


@pytest.fixture
def api(make_api):
    app, backend, provider, redis, s, cfg = make_api()
    with TestClient(app) as c:
        c.headers["X-API-Key"] = API_KEY
        c.backend, c.provider, c.redis, c.settings, c.cfg, c.app = backend, provider, redis, s, cfg, app
        yield c
