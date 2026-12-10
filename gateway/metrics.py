"""Метрики за чотирма золотими сигналами (Prometheus, GET /metrics)."""
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry()
B = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)

# 1. Затримка
REQUEST_LATENCY = Histogram("api_request_duration_seconds", "E2E latency", ["endpoint"], buckets=B, registry=REGISTRY)
TTFT = Histogram("api_ttft_seconds", "Time to first token (SSE)", buckets=B, registry=REGISTRY)
STAGE_LATENCY = Histogram("stage_duration_seconds", "Тривалість етапів", ["stage"], buckets=B, registry=REGISTRY)
# 2. Трафік
REQUESTS = Counter("api_requests_total", "Запити", ["endpoint", "status"], registry=REGISTRY)
TOKENS = Counter("llm_tokens_total", "Токени моделі", ["model", "direction"], registry=REGISTRY)
COST = Counter("llm_cost_usd_total", "Вартість", ["model"], registry=REGISTRY)
CACHE = Counter("cache_requests_total", "Кеш", ["result"], registry=REGISTRY)   # hit / miss / stale / bypass / skip
# 3. Помилки
PROVIDER_ERRORS = Counter("provider_errors_total", "Помилки провайдера", ["model", "code"], registry=REGISTRY)  # 429/5xx/timeout
FALLBACKS = Counter("provider_fallback_total", "Перехід на запасну модель", ["from_model", "to_model"], registry=REGISTRY)
DEGRADED = Counter("degraded_responses_total", "Чесна деградація (кеш / спробуйте пізніше)", ["mode"], registry=REGISTRY)
GUARD_BLOCKS = Counter("guardrail_blocks_total", "Спрацювання guardrails", ["stage", "reason"], registry=REGISTRY)
IDK = Counter("answers_idk_total", "Відповіді «не знаю»", registry=REGISTRY)
ANSWERS = Counter("answers_total", "Усі відповіді агента", registry=REGISTRY)
RATE_LIMITED = Counter("rate_limited_total", "429 від нашого API", ["reason"], registry=REGISTRY)  # rpm / budget
ALERTS = Counter("alerts_fired_total", "Алерти", ["name"], registry=REGISTRY)
# 4. Насичення
INFLIGHT = Gauge("api_inflight_requests", "Запити в обробці", registry=REGISTRY)
JOBS_QUEUE = Gauge("jobs_queued", "Фонові задачі в черзі/роботі", registry=REGISTRY)
BUDGET_USED = Gauge("budget_used_ratio", "Частка денного бюджету токенів", ["client"], registry=REGISTRY)
RPM_USED = Gauge("rate_limit_used_ratio", "Частка хвилинного ліміту", ["client"], registry=REGISTRY)
THROTTLE_WAIT = Histogram("provider_throttle_wait_seconds", "Очікування тротлінгу free tier", buckets=B, registry=REGISTRY)
BREAKER_OPEN = Gauge("provider_breaker_open", "Circuit breaker основної моделі відкритий", ["model"], registry=REGISTRY)
