"""Офлайн-сервер для перевірки скриптів (bench, eval_security) без ключа Gemini і без Redis:
  python tests/gateway/fake_server.py  ->  http://localhost:8001, ключ test-key-1"""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE)]
os.chdir(ROOT)
os.environ["GATEWAY_AUTOCREATE"] = "0"

import fakeredis.aioredis  # noqa: E402
import uvicorn  # noqa: E402

from agent.build import Runtime, load_cfg  # noqa: E402
from gateway.alerts import AlertManager  # noqa: E402
from gateway.app import create_app  # noqa: E402
from gateway.provider import ProviderGateway, maybe_faulty  # noqa: E402
from gateway.settings import load_settings  # noqa: E402
from gw_fakes import FakeBackend, GwFakeMcp, GwFakeSearch  # noqa: E402

s = load_settings("gateway.yaml", {"API_KEYS": json.dumps({"test-key-1": {"client": "fake", "rpm": 1000, "daily_tokens": 10**8}}),
                                   "LOG_DIR": "logs/fake"})
s.raw["provider"]["min_interval_s"] = 0
cfg = load_cfg()
cfg["tickets_path"] = "logs/fake/tickets.jsonl"
app = create_app(s, cfg)
app.state.redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
app.state.provider = ProviderGateway(maybe_faulty(FakeBackend(delay=0.05), os.environ), s,
                                     AlertManager(s["alerts"]["provider_degraded"], s.log_dir))
app.state.runtime = Runtime(cfg, search=GwFakeSearch(), mcp=GwFakeMcp())

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", 8001)), log_level="warning")
