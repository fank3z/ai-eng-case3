"""FastAPI-шар над агентом блоку 3.
POST /v1/ask (JSON) · POST /v1/ask/stream (SSE) · POST /v1/jobs (202) · GET /v1/jobs/{id}
POST /v1/actions/{id}/confirm (підтвердження людиною) · POST /v1/feedback · GET /metrics · GET /healthz · GET /readyz"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from prometheus_client import generate_latest

from agent.build import Runtime, load_cfg
from agent.executor import CallContext
from . import cache as C
from . import ratelimit as RL
from .alerts import AlertManager
from .async_agent import IDK_RE, instrument_tools, run_agent
from .guardrails import check_action_args, check_input, check_output
from .metrics import (ANSWERS, BUDGET_USED, CACHE, DEGRADED, GUARD_BLOCKS, IDK, INFLIGHT, JOBS_QUEUE, RATE_LIMITED,
                      REGISTRY, REQUEST_LATENCY, REQUESTS, RPM_USED, TTFT)
from .pii import install_log_masking, mask_obj, mask_text
from .provider import GeminiAsync, ProviderGateway, ProviderUnavailable, maybe_faulty
from .schemas import AskRequest, AskResponse, FeedbackRequest, JobRequest, JobStatus, PendingAction, Usage
from .settings import ApiKey, Settings, load_settings
from .tracing import Trace, TraceWriter, timed_method

log = logging.getLogger("gateway")
BLOCK_MSG = "Запит заблоковано політикою безпеки: схоже на спробу змінити інструкції асистента. Переформулюйте питання."
UNAVAILABLE_MSG = "Модель тимчасово недоступна (основна і запасна). Спробуйте пізніше."


# ---------------- залежності (у тестах підміняються через app.dependency_overrides) ----------------
def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_redis(request: Request):
    return request.app.state.redis


def get_provider(request: Request):
    return request.app.state.provider


async def get_runtime(request: Request) -> Runtime:
    st = request.app.state
    if st.runtime is None:
        async with st.runtime_lock:
            if st.runtime is None:
                st.runtime = await asyncio.to_thread(build_runtime, st.agent_cfg)
    return st.runtime


def build_runtime(agent_cfg: dict) -> Runtime:
    rt = Runtime(agent_cfg)
    try:   # прогрів і таймери підетапів пошуку (BM25 / embedding запиту / vector / rerank)
        s = rt.search._load()
        rt.search("аварія рівня Major", top_k=1)   # перший прогін моделей (холодний rerank > tool_timeout_s)
        timed_method(s.bm25, "scores", "search:bm25")
        timed_method(s.embedder, "embed", "search:embed_query")
        timed_method(s.store, "search", "search:vector")
        if getattr(s, "reranker", None) is not None:
            timed_method(s.reranker, "scores", "search:rerank")
    except Exception as e:  # pragma: no cover
        log.warning("search warm-up failed: %s", e)
    return rt


def get_api_key(request: Request, x_api_key: str | None = Header(None)) -> ApiKey:
    keys = request.app.state.settings.api_keys
    if not x_api_key or x_api_key not in keys:
        raise HTTPException(401, "Невідомий або відсутній X-API-Key")
    return keys[x_api_key]


# ---------------- lifespan ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    s: Settings = app.state.settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_masking()
    for n in ("httpx", "httpcore", "fastembed"):
        logging.getLogger(n).setLevel(logging.WARNING)
    app.state.http = httpx.AsyncClient(timeout=s["provider"]["timeout_s"])      # один async-клієнт на процес
    if getattr(app.state, "redis", None) is None:
        import redis.asyncio as aioredis
        app.state.redis = aioredis.from_url(s.redis_url, decode_responses=True)

    def notify(alert):
        if s.alert_webhook:
            asyncio.get_running_loop().create_task(_post_alert(app.state.http, s.alert_webhook, alert))
    app.state.alerts = AlertManager(s["alerts"]["provider_degraded"], s.log_dir, notify)
    if getattr(app.state, "provider", None) is None:
        import os
        backend = maybe_faulty(GeminiAsync(app.state.http, s.gemini_key, s["provider"]["timeout_s"]), os.environ)
        app.state.provider = ProviderGateway(backend, s, app.state.alerts)
    app.state.tracer = TraceWriter(s.log_dir)
    app.state.runtime = getattr(app.state, "runtime", None)
    import os
    if app.state.runtime is None and os.getenv("GATEWAY_WARMUP", "1") == "1":
        t0 = time.perf_counter()   # прогрів: індекс + embedding + rerank до першого запиту
        app.state.runtime = await asyncio.to_thread(build_runtime, app.state.agent_cfg)
        log.info("warm-up done in %.1f s", time.perf_counter() - t0)
    app.state.runtime_lock = asyncio.Lock()
    app.state.sessions = OrderedDict()
    app.state.instance = uuid.uuid4().hex[:8]
    app.state.corpus = C.corpus_fingerprint(app.state.agent_cfg)
    try:
        await reconcile_jobs(app.state.redis, app.state.instance)
    except Exception as e:
        log.warning("reconcile jobs skipped: %s", e)
    yield
    await app.state.http.aclose()
    if app.state.runtime is not None and hasattr(app.state.runtime, "close"):
        app.state.runtime.close()


async def _post_alert(http, url, alert):
    try:
        await http.post(url, json={"text": f"🚨 {alert['alert']}: {alert['failed']}/{alert['calls']} невдалих викликів "
                                           f"основної моделі за {alert['window_s']} с. Runbook: {alert['runbook']}"})
    except Exception as e:
        log.warning("alert webhook failed: %s", e)


def create_app(settings: Settings | None = None, agent_cfg: dict | None = None) -> FastAPI:
    app = FastAPI(title="NOC Agent API", version="4.0", lifespan=lifespan)
    app.state.settings = settings or load_settings()
    app.state.agent_cfg = agent_cfg or load_cfg(app.state.settings.agent_config)

    from redis.exceptions import RedisError

    @app.exception_handler(RedisError)
    async def redis_unavailable(request, exc):
        return JSONResponse({"detail": "Redis недоступний: ліміти й кеш не працюють. Спробуйте пізніше."}, status_code=503, headers={"Retry-After": "30"})

    @app.middleware("http")
    async def metrics_mw(request: Request, call_next):
        INFLIGHT.inc()
        t0 = time.perf_counter()
        status = 500
        try:
            resp = await call_next(request)
            status = resp.status_code
            return resp
        finally:
            INFLIGHT.dec()
            ep = request.url.path if not request.url.path.startswith("/v1/jobs/") else "/v1/jobs/{id}"
            REQUESTS.labels(ep, str(status)).inc()
            REQUEST_LATENCY.labels(ep).observe(time.perf_counter() - t0)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(redis=Depends(get_redis)):
        try:
            await redis.ping()
        except Exception as e:
            raise HTTPException(503, f"redis: {e}")
        return {"status": "ready"}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        return PlainTextResponse(generate_latest(REGISTRY).decode(), media_type="text/plain; version=0.0.4")

    @app.post("/v1/ask", response_model=AskResponse)
    async def ask(req: AskRequest, request: Request, key: ApiKey = Depends(get_api_key), redis=Depends(get_redis),
                  provider=Depends(get_provider), rt: Runtime = Depends(get_runtime)):
        await enforce_limits(redis, key, request.app.state.settings)
        trace = Trace("/v1/ask", key.client)
        try:
            return await answer(request.app, req, key, redis, provider, rt, trace)
        finally:
            request.app.state.tracer.write(trace)

    @app.post("/v1/ask/stream")
    async def ask_stream(req: AskRequest, request: Request, key: ApiKey = Depends(get_api_key),
                         redis=Depends(get_redis), provider=Depends(get_provider), rt: Runtime = Depends(get_runtime)):
        await enforce_limits(redis, key, request.app.state.settings)
        trace = Trace("/v1/ask/stream", key.client)
        q: asyncio.Queue = asyncio.Queue()
        t0 = time.perf_counter()
        streamer = SentenceStreamer(q)

        async def produce():
            try:
                resp = await answer(request.app, req, key, redis, provider, rt, trace, stream_cb=streamer.feed)
                await streamer.flush()
                data = resp.model_dump()
                data["replaced"] = streamer.sent_text.strip() != resp.answer.strip() and bool(streamer.sent_text)
                await q.put(("done", data))
            except HTTPException as e:
                await q.put(("error", {"status": e.status_code, "detail": e.detail,
                                       "retry_after": (e.headers or {}).get("Retry-After")}))
            except Exception as e:  # pragma: no cover
                log.exception("stream failed")
                await q.put(("error", {"status": 500, "detail": type(e).__name__}))
            finally:
                request.app.state.tracer.write(trace)
                await q.put(None)

        async def events():
            task = asyncio.create_task(produce())
            yield sse("meta", {"trace_id": trace.trace_id})
            first = True
            while True:
                item = await q.get()
                if item is None:
                    break
                ev, data = item
                if ev == "token" and first:
                    first = False
                    TTFT.observe(time.perf_counter() - t0)
                    trace.attrs["ttft_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                yield sse(ev, data)
            await task
        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/v1/jobs", status_code=202)
    async def create_job(req: JobRequest, request: Request, bg: BackgroundTasks, key: ApiKey = Depends(get_api_key),
                         redis=Depends(get_redis), provider=Depends(get_provider), rt: Runtime = Depends(get_runtime)):
        await enforce_limits(redis, key, request.app.state.settings)
        job_id = uuid.uuid4().hex[:16]
        st = JobStatus(job_id=job_id, status="queued", total=len(req.questions))
        await save_job(redis, st, key.client, request.app.state.instance, request.app.state.settings)
        bg.add_task(run_job, request.app, job_id, req.questions, key, redis, provider, rt)
        return {"job_id": job_id, "status": "queued", "status_url": f"/v1/jobs/{job_id}"}

    @app.get("/v1/jobs/{job_id}", response_model=JobStatus)
    async def get_job(job_id: str, key: ApiKey = Depends(get_api_key), redis=Depends(get_redis)):
        raw = await redis.get(f"job:{job_id}")
        if not raw:
            raise HTTPException(404, "job not found")
        d = json.loads(raw)
        if d.pop("client") != key.client:
            raise HTTPException(404, "job not found")
        d.pop("instance", None)
        return JobStatus(**d)

    @app.post("/v1/actions/{action_id}/confirm")
    async def confirm_action(action_id: str, request: Request, key: ApiKey = Depends(get_api_key),
                             redis=Depends(get_redis), rt: Runtime = Depends(get_runtime)):
        raw = await redis.getdel(f"action:{action_id}")          # одноразове підтвердження
        if not raw:
            raise HTTPException(404, "Дію не знайдено або термін підтвердження минув")
        a = json.loads(raw)
        if a["client"] != key.client:
            raise HTTPException(404, "Дію не знайдено")
        bad = check_action_args(a["tool"], a["args"])
        if bad:
            GUARD_BLOCKS.labels("action", bad.split(":")[0]).inc()
            raise HTTPException(422, f"Дію заблоковано guardrails: {bad}")
        agent = rt.build(lambda t, x: True, request.app.state.agent_cfg["tickets_path"])
        ctx = CallContext(session_id=a["session_id"], user_text=a["user_text"])
        res = await asyncio.to_thread(agent.ex.call, a["tool"], a["args"], ctx)
        if isinstance(res, dict) and res.get("error"):
            raise HTTPException(409, res)
        return {"action_id": action_id, "result": res}

    @app.post("/v1/feedback")
    async def feedback(req: FeedbackRequest, request: Request, key: ApiKey = Depends(get_api_key)):
        sess = request.app.state.sessions.get((key.client, req.session_id))
        if sess is None:
            raise HTTPException(404, "Сесію не знайдено")
        corr = mask_text(req.correction)[0] if req.correction else None
        sess.long.add_feedback(sess.last_q, sess.last_a, req.rating, corr)
        return {"saved": True, "applies_to": "наступні відповіді цієї сесії і користувача"}

    return app


# ---------------- спільна логіка ----------------
def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class SentenceStreamer:
    """Стрім токенів з маскуванням PII: віддаємо текст до кінця речення/рядка, щоб номер телефону не розірвався між чанками."""

    def __init__(self, q):
        self.q, self.buf, self.sent_text = q, "", ""

    async def feed(self, delta: str):
        self.buf += delta
        cut = max(self.buf.rfind(". "), self.buf.rfind("\n"), self.buf.rfind("! "), self.buf.rfind("? "))
        if cut > 0 and cut + 1 < len(self.buf):
            out, self.buf = self.buf[: cut + 1], self.buf[cut + 1:]
            await self._emit(out)

    async def _emit(self, text):
        masked = mask_text(text)[0]
        self.sent_text += masked
        await self.q.put(("token", {"text": masked}))

    async def flush(self):
        if self.buf:
            out, self.buf = self.buf, ""
            await self._emit(out)


async def enforce_limits(redis, key: ApiKey, s: Settings):
    r = await RL.check_rate(redis, key.key, key.rpm, s["rate_limit"]["window_s"])
    RPM_USED.labels(key.client).set(min(1.0, r.used / max(1, key.rpm)))
    if not r.allowed:
        RATE_LIMITED.labels("rpm").inc()
        raise HTTPException(429, f"Перевищено ліміт {key.rpm} запитів за {s['rate_limit']['window_s']} с",
                            headers={"Retry-After": str(r.retry_after)})
    b = await RL.check_budget(redis, key.key, key.daily_tokens)
    BUDGET_USED.labels(key.client).set(min(1.0, b.used / max(1, key.daily_tokens)))
    if not b.allowed:
        RATE_LIMITED.labels("budget").inc()
        raise HTTPException(429, f"Вичерпано денний бюджет {key.daily_tokens} токенів",
                            headers={"Retry-After": str(b.retry_after)})


def _session(app, rt, agent, key: ApiKey, session_id):
    mem_dir = app.state.agent_cfg["memory"]["long_term_dir"]
    if not session_id:
        s = rt.session(agent, f"{key.client}", mem_dir)
        return s
    sessions = app.state.sessions
    k = (key.client, session_id)
    if k in sessions:
        s = sessions.pop(k)
        sessions[k] = s
        agent._mem_holder["long"] = s.long
        return s
    s = rt.session(agent, f"{key.client}-{session_id}", mem_dir)
    s.id = session_id
    sessions[k] = s
    while len(sessions) > 1000:
        sessions.popitem(last=False)
    return s


async def answer(app, req: AskRequest, key: ApiKey, redis, provider, rt, trace: Trace, stream_cb=None) -> AskResponse:
    s: Settings = app.state.settings
    acfg = app.state.agent_cfg
    trace.attrs.update({"role": key.role, "session": bool(req.session_id)})

    # 1) guardrails на вході: PII -> маски, prompt injection -> блок без виклику моделі
    with trace.span("guard_input") as sp:
        g = check_input(req.question)
        sp.update(pii=g.pii, injection_score=g.injection_score, allowed=g.allowed)
    if not g.allowed:
        GUARD_BLOCKS.labels("input", g.reason).inc()
        trace.event("blocked", stage="input", reason=g.reason)
        if stream_cb:
            await stream_cb(BLOCK_MSG)
        return AskResponse(answer=BLOCK_MSG, trace_id=trace.trace_id, blocked=g.reason, pii_masked=g.pii)
    question = g.text
    trace.attrs["question"] = question          # уже замасковане

    # 2) кеш
    ckey = C.cache_key(question, provider.models, acfg, key.role, s["cache"]["version"], app.state.corpus)
    if req.use_cache and not req.session_id:
        with trace.span("cache") as sp:
            hit = await C.get(redis, ckey)
            sp["hit"] = bool(hit)
        if hit:
            CACHE.labels("hit").inc()
            if stream_cb:
                await stream_cb(hit["answer"])
            return AskResponse(**{**hit, "trace_id": trace.trace_id, "cached": True, "usage": Usage(), "stages_ms": trace.stages()})
        CACHE.labels("miss").inc()
    else:
        CACHE.labels("bypass").inc()

    # 3) агент
    pending: list[dict] = []
    blocked_actions: list[str] = []

    def confirm(tool, args):          # викликається Executor'ом у потоці інструмента
        bad = check_action_args(tool, args)
        if bad:
            blocked_actions.append(bad)
            GUARD_BLOCKS.labels("action", bad.split(":")[0]).inc()
            trace.event("action_blocked", tool=tool, reason=bad)
            return False
        pending.append({"tool": tool, "args": args})
        return False                  # виконання — лише через POST /v1/actions/{id}/confirm
    agent = rt.build(confirm, acfg["tickets_path"])
    instrument_tools(agent, trace)
    sess = _session(app, rt, agent, key, req.session_id)
    has_memory = bool(sess.long.prompt_block())
    try:
        run = await run_agent(agent, sess, question, provider, trace, stream_cb, s["request_timeout_s"])
    except ProviderUnavailable as e:
        trace.event("provider_unavailable", attempts=e.attempts)
        stale = await C.get_stale(redis, ckey) if not req.session_id else None
        if stale:
            DEGRADED.labels("stale_cache").inc()
            if stream_cb:
                await stream_cb(stale["answer"])
            return AskResponse(**{**stale, "trace_id": trace.trace_id, "cached": True, "degraded": "stale_cache",
                                  "usage": Usage(), "stages_ms": trace.stages()})
        DEGRADED.labels("unavailable").inc()
        raise HTTPException(503, UNAVAILABLE_MSG, headers={"Retry-After": "60"})

    # 4) guardrails на виході
    with trace.span("guard_output") as sp:
        out = check_output(run.answer, run.doc_ids, run.source_text)
        sp.update(issues=out.rules, pii=out.pii)
    for issue in out.rules:
        GUARD_BLOCKS.labels("output", issue.split(":")[0]).inc()
    text = out.text
    actions = []
    for p in pending:
        aid = uuid.uuid4().hex[:12]
        await redis.set(f"action:{aid}", json.dumps({**p, "client": key.client, "session_id": sess.id,
                                                    "user_text": question}, ensure_ascii=False), ex=900)
        actions.append(PendingAction(action_id=aid, tool=p["tool"], args=p["args"],
                                     confirm_url=f"/v1/actions/{aid}/confirm"))
    if actions:
        text = ("Потрібне підтвердження людиною: " + "; ".join(f"{a.tool} {json.dumps(a.args, ensure_ascii=False)}"
                for a in actions) + ". Дію ще НЕ виконано. Підтвердіть: POST " + actions[0].confirm_url)
    if blocked_actions:
        text += "\n\n⚠️ Дію заблоковано guardrails: " + ", ".join(blocked_actions)
    ANSWERS.inc()
    if IDK_RE.search(text[:200]) and not run.tool_calls or run.guard in ("no_evidence", "empty_answer"):
        IDK.inc()
    tokens = run.tokens_in + run.tokens_out
    used = await RL.add_tokens(redis, key.key, tokens)
    BUDGET_USED.labels(key.client).set(min(1.0, used / max(1, key.daily_tokens)))
    resp = AskResponse(answer=text, trace_id=trace.trace_id, sources=sorted(run.doc_ids), models=run.models,
                       fallback=run.fallback, stop_reason=run.stop_reason, pii_masked=g.pii + out.pii,
                       guardrails=out.rules + blocked_actions + (["injection_in_documents"] if any(
                           e["event"] == "injection_flagged" for e in run.agent_trace) else []),
                       pending_actions=actions,
                       usage=Usage(tokens_in=run.tokens_in, tokens_out=run.tokens_out,
                                   cost_usd=round(trace.cost_usd, 8), steps=run.steps),
                       stages_ms=trace.stages())
    trace.attrs.update({"stop_reason": run.stop_reason, "tools": [c["name"] for c in run.tool_calls],
                        "agent_events": sorted({e["event"] for e in run.agent_trace})})
    ok, why = C.cacheable(run, actions, req.session_id, False)
    if ok and has_memory:
        ok, why = False, "user_memory"
    if ok and req.use_cache:
        await C.put(redis, ckey, resp.model_dump(exclude={"trace_id", "usage", "stages_ms", "cached"}),
                    s["cache"]["ttl_s"], s["cache"]["stale_ttl_s"])
    else:
        CACHE.labels("skip").inc()
        trace.attrs["cache_skip"] = why
    return resp


async def save_job(redis, st: JobStatus, client: str, instance: str, s: Settings):
    d = {**mask_obj(st.model_dump()), "client": client, "instance": instance}
    async with redis.pipeline(transaction=True) as p:
        p.set(f"job:{st.job_id}", json.dumps(d, ensure_ascii=False), ex=s["jobs"]["ttl_s"])
        if st.status in ("queued", "running"):
            p.sadd("jobs:active", st.job_id)
        else:
            p.srem("jobs:active", st.job_id)
        await p.execute()
    JOBS_QUEUE.set(await redis.scard("jobs:active"))


async def run_job(app, job_id, questions, key, redis, provider, rt):
    s = app.state.settings
    st = JobStatus(job_id=job_id, status="running", total=len(questions))
    await save_job(redis, st, key.client, app.state.instance, s)
    try:
        for q in questions:
            b = await RL.check_budget(redis, key.key, key.daily_tokens)
            if not b.allowed:
                st.results.append({"question": q, "error": "token_budget"})
                st.progress += 1
                continue
            trace = Trace("/v1/jobs", key.client)
            try:
                r = await answer(app, AskRequest(question=q), key, redis, provider, rt, trace)
                st.results.append({"question": q, "answer": r.answer, "trace_id": r.trace_id, "cached": r.cached})
            except HTTPException as e:
                st.results.append({"question": q, "error": str(e.detail)})
            finally:
                app.state.tracer.write(trace)
            st.progress += 1
            await save_job(redis, st, key.client, app.state.instance, s)
        st.status = "done"
    except Exception as e:  # pragma: no cover
        st.status, st.error = "failed", f"{type(e).__name__}: {e}"
    await save_job(redis, st, key.client, app.state.instance, s)


async def reconcile_jobs(redis, instance: str):
    """Після перезапуску: задачі, що були queued/running в іншому процесі, не відновлюються, а чесно позначаються lost."""
    for jid in await redis.smembers("jobs:active"):
        raw = await redis.get(f"job:{jid}")
        if not raw:
            await redis.srem("jobs:active", jid)
            continue
        d = json.loads(raw)
        if d.get("instance") != instance:
            d.update(status="lost", error="Сервер перезапустився під час виконання. Надішліть задачу ще раз.")
            await redis.set(f"job:{jid}", json.dumps(d, ensure_ascii=False), keepttl=True)
            await redis.srem("jobs:active", jid)


app = None
try:   # для `uvicorn gateway.app:app`; у тестах використовується create_app()
    import os
    if os.getenv("GATEWAY_AUTOCREATE", "1") == "1" and Path("gateway.yaml").exists():
        app = create_app()
except Exception as _e:  # pragma: no cover
    log.warning("app autocreate skipped: %s", _e)
