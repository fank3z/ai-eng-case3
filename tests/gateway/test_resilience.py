"""Деградація інфраструктури: Redis недоступний -> 503 + Retry-After; збій запису trace не ламає відповідь."""
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from gw_fakes import API_KEY


class BrokenRedis:
    def pipeline(self, *a, **k):
        raise RedisConnectionError("redis down")

    async def get(self, *a, **k):
        raise RedisConnectionError("redis down")


def test_redis_down_is_503_not_500(make_api):
    from gateway.app import get_redis
    app, *_ = make_api()
    app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    with TestClient(app) as c:
        r = c.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"


def test_trace_write_failure_does_not_break_answer(make_api):
    app, backend, provider, redis, s, cfg = make_api()
    with TestClient(app) as c:
        c.app.state.tracer.path = s.log_dir          # директорія замість файлу -> OSError при записі
        r = c.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 200 and r.json()["answer"]