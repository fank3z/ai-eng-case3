# NOC Agent — production-шар (кейс 4)

Агент блоку 3 (RAG блоку 2 + MCP + пам'ять) загорнутий у FastAPI-сервіс: ключі, ліміти, бюджет токенів, кеш, SSE, фонові задачі, guardrails, trace, метрики, алерт і failover. Код блоків 1–3 не переписано: API викликає ті самі `Runtime`, `Executor`, інструменти та guard-функції агента. Звіт про бенчмарк, вартість та оптимізацію — у [REPORT.md](REPORT.md). Звіти попередніх блоків — у `docs/`.

## Запуск

```bash
cp .env.example .env              # вписати GEMINI_API_KEY і свої API_KEYS
docker compose up --build         # або: make up   (API :8000 + Redis)
```

```bash
curl -s localhost:8000/v1/ask -H "X-API-Key: dev-key-change-me" -H "Content-Type: application/json" \
     -d '{"question":"Що вважається аварією рівня Major?"}'
curl -N localhost:8000/v1/ask/stream -H "X-API-Key: dev-key-change-me" -H "Content-Type: application/json" \
     -d '{"question":"Що вважається аварією рівня Major?"}'
```

| Ендпоінт | Що робить |
|---|---|
| `POST /v1/ask` | JSON-відповідь (`AskResponse`: answer, sources, usage з вартістю, stages_ms, trace_id, guardrails, pending_actions) |
| `POST /v1/ask/stream` | SSE: `meta` → `token`… → `done` (повний `AskResponse`) або `error` |
| `POST /v1/jobs` → `202` | пакет до 20 питань у фоні, повертає `job_id` |
| `GET /v1/jobs/{id}` | `queued / running / done / failed / lost` + результати |
| `POST /v1/actions/{id}/confirm` | підтвердження людиною дії з побічним ефектом (тікет) |
| `POST /v1/feedback` | оцінка й виправлення останньої відповіді сесії (пам'ять блоку 3) |
| `GET /metrics`, `/healthz`, `/readyz` | Prometheus, liveness, readiness (Redis) |

Неправильне тіло запиту (немає `question`, зайве поле, понад 2000 символів, невалідний `session_id`, зламаний JSON) отримує **422** від Pydantic, а не 500.

**Тести** (offline: модель, Redis, пошук і MCP підміняються через `app.dependency_overrides`, мережі немає): `make test-api` (`pytest tests/gateway`). CI: `.github/workflows/api.yml` на кожен push запускає тести, `docker compose config` і `docker build`.

## Архітектура

```mermaid
flowchart LR
  C[Клієнт] -->|X-API-Key| GW
  subgraph GW[Gateway · FastAPI]
    A[Auth + rate limit<br/>INCR+EXPIRE у MULTI] --> B[Денний бюджет токенів]
    B --> GI[Guardrails вхід<br/>PII-маски · injection]
    GI --> K{Кеш Redis}
    K -->|hit| OUT
    GI -.->|блок| OUT
  end
  K -->|miss| R
  subgraph R[Reasoning · агент блоку 3]
    L[async цикл<br/>ліміти кроків/токенів/часу] --> EX[Executor<br/>схеми · retry · intent guard]
  end
  EX --> RET
  subgraph RET[Retrieval · блок 2]
    S[BM25 + vector + rerank] --> SAN[Санітизація ін'єкцій<br/>+ стиснення фрагментів]
  end
  EX --> MCP[MCP: паспорт сайту, аварії<br/>read-only токен]
  EX -->|тікет| HC[Підтвердження людиною<br/>POST /actions/id/confirm]
  subgraph MEM[Memory]
    ST[Коротка: сесія] --- LT[Довга: файли .memory]
  end
  L --- MEM
  L --> FO
  subgraph FO[Failover]
    P1[Gemini 3.5 Flash-Lite] -->|5xx/429/timeout, breaker| P2[Gemini 3.5 Flash]
    P2 -->|обидві лежать| ST2[stale-кеш або 503 + Retry-After]
  end
  R --> GO[Guardrails вихід<br/>цитати · URL · PII] --> OUT[Відповідь JSON/SSE]
  GW -.-> OBS[(trace JSONL · /metrics · алерт)]
  R -.-> OBS
  FO -.-> OBS
```

| Шар | Де в коді |
|---|---|
| gateway | `gateway/app.py`, `ratelimit.py`, `cache.py`, `schemas.py`, `guardrails.py`, `pii.py` |
| reasoning | `gateway/async_agent.py` (async-цикл) поверх `agent/` блоку 3 |
| retrieval | `src/retrieval` блоку 2 + `agent/search_opt.py` (санітизація, оптимізація) |
| memory | `agent/memory.py` блоку 3; сесії API — in-process LRU (1000) |
| failover | `gateway/provider.py`: ланцюжок моделей, retry, circuit breaker, тротлінг; деградація — `app.py` |
| observability | `gateway/tracing.py`, `metrics.py`, `alerts.py` |

**Async.** Один `httpx.AsyncClient` створюється в `lifespan`; виклики Gemini — `await` (REST і `streamGenerateContent?alt=sse`). Синхронні інструменти й пошук блоку 3 виконуються через `asyncio.to_thread`, щоб не блокувати event loop. Тест `test_concurrent_requests_are_not_serialized`: 10 одночасних запитів × 2 виклики моделі по 0,4 с завершуються менш ніж за 3 с (послідовно це було б 8 с). Тест `test_no_sync_http_or_sleep_inside_async_def` статично перевіряє, що в `async def` немає `requests` і `time.sleep`.

## Кеш: що кешується і що ні

Ключ — це `sha256` від нормалізованого питання (NFC, регістр, пробіли, пунктуація), ланцюжка моделей, версій system-промпту й описів інструментів, параметрів retrieval і оптимізації, ліміту кроків, ролі ключа, відбитка корпусу (хеші документів із `manifest.json`) та `cache.version`. Після зміни промпту, моделі чи корпусу ключ змінюється сам. TTL — 1 год, stale-копія живе 24 год і використовується лише для деградації. Перевірки: `test_cache_key_depends_on_prompt_model_role_corpus`, `test_cache_hit_on_normalized_question`, `test_ttl_is_set`.

**Не кешуються** (`gateway/cache.py::cacheable`), бо інакше користувач отримає неправду або чужі дані:

| Що | Чому |
|---|---|
| помилки, 503, таймаути, відповіді після помилки інструмента | збій має пройти, а не жити годину в кеші |
| відповіді запасної моделі та stale-відповіді | інша якість; коли основна модель повернеться, відповідь треба перегенерувати |
| відповіді з `get_active_alarms` / `get_site_info` | живі дані мережі: аварія за 5 хв може зникнути або з'явитися |
| дії з побічним ефектом (`create_ticket`, `remember_preference`) і очікування підтвердження | повторний запит не має повертати чужу або вже виконану дію |
| сесійні запити (`session_id`) і запити користувачів з довгою пам'яттю | відповідь залежить від історії та вподобань конкретної людини |
| відповіді, зупинені лімітами (`max_steps`, `token_budget`, `request_timeout`) | це частковий результат |
| заблоковані guardrails | модель не викликалась, кешувати нічого |

Питання з PII кешуються лише після маскування, тому в ключі й значенні є тільки `[PHONE]`, `[INN]` тощо.

## Ліміти і бюджет

- **Rate limit на API-ключ:** фіксоване вікно 60 с, `INCR` і `EXPIRE` в одній транзакції `MULTI/EXEC` (`redis.pipeline(transaction=True)`). Перевищення дає **429** з `Retry-After` до кінця вікна.
- **Денний бюджет токенів на ключ:** перед запитом перевіряється, чи бюджет ще не вичерпано; після відповіді фактичні `usage` (input + output + thinking) додаються через `INCRBY` + `EXPIRE` до півночі UTC. Перевищення дає 429 з `Retry-After` до півночі UTC. Запит, що почався в межах бюджету, може перевищити його не більш ніж на один запит; це обмежено `token_budget` агента (30k).
- **Глобальний тротлінг провайдера** (`provider.min_interval_s: 7`) розрахований на free tier Gemini, щоб 20 клієнтів не отримували 429 від Google. На платному тарифі його слід вимкнути (`0`).

## Фонові задачі

`POST /v1/jobs` повертає `202` і `job_id`; виконання йде через `BackgroundTasks` FastAPI, а стан зберігається в Redis (`job:{id}`, TTL 24 год). Для кожного питання окремо перевіряється денний бюджет.

**Що буде при перезапуску:** задача виконується в процесі API, тому під час рестарту вона зупиняється. Під час старту `lifespan` викликає `reconcile_jobs`: задачі зі статусом `queued/running`, створені іншим процесом, отримують статус **`lost`** і повідомлення «надішліть ще раз». Тихо зависнути в `running` вони не можуть (`test_running_job_becomes_lost_after_restart`).

**Чому BackgroundTasks, а не черга з worker'ом:** задача — це read-only пакет до 20 питань, тож її безпечно повторити, а `create_ticket` у фоні не виконується, бо потребує підтвердження людиною. Черга (arq/RQ + окремий worker) дала б доставку хоча б один раз і переживала б рестарт, але додала б окремий сервіс, ретраї й ідемпотентність на рівні задачі. Для одного інстансу і пакетів на кілька хвилин це не окупається. Якщо задачі стануть довгими або з побічними діями, перейду на arq з тим самим ключем стану в Redis.

## Модель загроз (lethal trifecta)

| Умова | Є в системі? | Звідки |
|---|---|---|
| Приватні дані | так | паспорти сайтів і аварії (MCP), тікети, довга пам'ять користувача, PII в питаннях (телефони, ІПН) |
| Недовірений контент | так | текст питання; документи корпусу (можуть містити вбудовані інструкції); текст тікетів |
| Зовнішній канал | частково | `create_ticket` пише в систему, яку читають інші; посилання й markdown у відповіді можуть винести дані назовні |

Комбінацію розірвано **на каналі назовні** і **на дії**:

1. В агента немає жодного інструмента, який надсилає дані назовні (email чи довільний HTTP). Webhook алерту отримує лише агреговані лічильники.
2. URL у відповіді, яких немає в знайдених джерелах, вирізаються кодом (`check_output`), а не промптом.
3. `create_ticket` виконується лише через окремий `POST /v1/actions/{id}/confirm` від людини з тим самим API-ключем. Підтвердження одноразове, діє 15 хв і виконується за ідемпотентним ключем блоку 3. Перед цим спрацьовує intent guard блоку 3: дія блокується, якщо користувач не просив тікет. Аргументи дії перевіряються на URL, PII та ін'єкції (`check_action_args`).
4. Речення з інструкціями в документах вирізаються до того, як їх побачить модель. У trace лишається подія `injection_flagged`.
5. MCP-токен з мінімальними правами: лише читання, доступ обмежений роллю й регіоном (блок 3).

**PII.** Власні правила для українських даних у `gateway/pii.py`: телефони `+380…`, `380…`, `0XX…` з пробілами, дефісами й дужками; ІПН — 10 цифр **з перевіркою контрольної суми**, щоб не маскувати TAC і коди аварій; IBAN UA, картки за Luhn, email, паспорти. Маскування виконується перед викликом моделі (питання, відповіді інструментів, вихід моделі), перед записом у trace (`mask_obj`), у **кожному** записі логів (`logging`-фільтр на root) і в результатах jobs. Перевірки: `test_pii_masked_before_model_and_in_trace_and_logs` і `test_pii_no_false_positives_on_telecom_ids` (SITE-0412, TAC 24795 тощо не маскуються).

## Observability

**Trace:** власний JSON-лог `logs/traces.jsonl`, один рядок на запит зі спільним `trace_id`, який також повертається клієнту. Етапи: `guard_input`, `cache`, `throttle`, `llm:<модель>` (токени, вартість, TTFT, fallback), `tool:<інструмент>` із вкладеними `search:embed_query / bm25 / vector / rerank`, `guard_output`. Також записуються події `blocked`, `fallback`, `limit_reached`, `action_blocked` і `provider_unavailable`.

**Метрики** (`GET /metrics`):

| Сигнал | Метрики |
|---|---|
| Затримка | `api_request_duration_seconds{endpoint}`, `api_ttft_seconds`, `stage_duration_seconds{stage}` |
| Трафік | `api_requests_total{endpoint,status}`, `llm_tokens_total{model,direction}`, `llm_cost_usd_total`, `cache_requests_total{result}` |
| Помилки | `provider_errors_total{model,code}` (429/503/timeout провайдера), `provider_fallback_total`, `degraded_responses_total`, `guardrail_blocks_total{stage,reason}`, `answers_idk_total` / `answers_total` (частка «не знаю»), `rate_limited_total` |
| Насичення | `rate_limit_used_ratio{client}`, `budget_used_ratio{client}`, `jobs_queued`, `api_inflight_requests`, `provider_throttle_wait_seconds`, `provider_breaker_open` |

### Алерт `provider_degraded`

- **Умова:** не менше 30 % невдалих викликів **основної** моделі (5xx, 429, timeout) за 5 хв при мінімум 10 викликах. Cooldown — 15 хв, тому алерт не спамить, а поодинокі помилки його не викликають (`test_alert_not_fired_on_rare_errors`).
- **Кому:** on-call інженеру NOC-AI у Teams-канал `#noc-ai-alerts` через `ALERT_WEBHOOK_URL`. Дубль пишеться в `logs/alerts.jsonl` і WARNING у лог.
- **Що робити** (runbook є в тексті алерту):
  1. Визначити тип помилки: 429 квоти чи 503 high demand (`provider_errors_total{code}`, status.cloud.google.com).
  2. Якщо це 429, зменшити `rate_limit.default_rpm` або перейти на paid tier.
  3. Якщо 503 триває понад 30 хв, переставити запасну модель першою в `gateway.yaml → models` і повідомити користувачів.
  4. Стежити за `provider_fallback_total` і `degraded_responses_total`.
- **Чому це вимагає дії:** fallback тримає сервіс, але запасна модель дорожча (\$1.50/\$9.00 проти \$0.30/\$2.50 — у 5 разів дорожча за input і в 3,6 раза за output) і має свою квоту. Якщо нічого не зробити, через кілька годин буде або перевитрата бюджету, або 503 для всіх.
- **Як перевірити:** тести `test_alert_fires_through_api_when_primary_is_down` і `test_alert_fires_once_with_cooldown`. Наживо: `make demo-fault` (`PROVIDER_FAULT=503` лише для основної моделі), 10 запитів, після чого в `logs/alerts.jsonl` з'являється запис, а `alerts_fired_total` дорівнює 1.

## Failover

- **Таймаут, 5xx або 429 від основної моделі:** один повтор, далі **запасна модель**. Відповідь містить `fallback: true`, а в trace є подія `fallback`. Після 3 невдач поспіль **circuit breaker** на 60 с пускає запити одразу на запасну модель.
- **Обидві моделі лежать:** якщо є stale-копія цієї відповіді, повертається вона з `degraded: "stale_cache"`. Інакше — **503** з `Retry-After: 60` і текстом «спробуйте пізніше», а не 500.
- **Прапорець збою** (як `FAULTS` у блоці 3): `PROVIDER_FAULT=503|429|timeout`, `PROVIDER_FAULT_MODELS=<модель>`.
- **Перевірки:** `test_fallback_on_primary_503`, `test_fallback_on_timeout`, `test_circuit_breaker_skips_dead_primary`, `test_all_models_down_uses_stale_cache`, `test_all_models_down_without_cache_is_503_not_500`, `test_sse_error_event_when_all_models_down`.
- **Обмеження:** якщо основна модель падає **посеред** циклу з інструментами, історія з її thought signatures передається запасній моделі зі службовим значенням `skip_thought_signature_validator`. Це перевірено лише офлайн; на живому API демонструється збій з першого кроку.
