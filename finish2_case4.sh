#!/usr/bin/env bash
# Кейс 4, частина 2: фікс алерту (breaker), REPORT.md з реальними цифрами, повторна перевірка алерту, коміт.
#   Запуск:  nohup bash finish2_case4.sh > finish2_case4.log 2>&1 &
#   Статус:  cat case4b_status.txt
set -u
cd "$(dirname "$0")"
ST=case4b_status.txt; API=http://localhost:8000; N=5
touch "$ST"
now(){ date -u +%H:%M; }
is_done(){ grep -q "^✅ \[$1/" "$ST"; }
mark(){ sed -i '/^⏳/d' "$ST"; echo "✅ [$1/$N] $2 — $(now) UTC" >> "$ST"; }
cur(){ sed -i '/^⏳/d' "$ST"; echo "⏳ [$1/$N] $2 — старт $(now) UTC" >> "$ST"; echo "===== [$1/$N] $2 $(date -u)"; }
fail(){ sed -i '/^⏳/d' "$ST"; echo "❌ [$1/$N] $2 — $(now) UTC. Надішліть: tail -40 finish2_case4.log" >> "$ST"; exit 1; }
wait_api(){ for _ in $(seq 1 72); do curl -fs $API/readyz >/dev/null 2>&1 && return 0; sleep 5; done; return 1; }
envval(){ python -c "import re,sys;s=open('.env',encoding='utf-8').read();m=re.search(r'^$1=(.*)$',s,re.M);print(m.group(1).strip() if m else '')"; }
BENCH_KEY=$(python -c "import json,re;s=open('.env',encoding='utf-8').read();k=json.loads(re.search(r'^API_KEYS=(.*)$',s,re.M).group(1));print(next(x for x,v in k.items() if v.get('client')=='bench'))")
unset PROVIDER_FAULT PROVIDER_FAULT_MODELS
grep -qxF 'case4b_status.txt' .gitignore || echo 'case4b_status.txt' >> .gitignore

# ---------- 1. Алерт рахує пропуски через breaker + тест ----------
if ! is_done 1; then
  cur 1 "фікс алерту: виклик, пропущений через breaker, = невдача"
  python - <<'EOF' || fail 1 "не вдалося змінити gateway/provider.py"
p = "gateway/provider.py"; s = open(p, encoding="utf-8").read()
old = '                attempts.append((model, "breaker_open"))\n                continue'
new = ('                attempts.append((model, "breaker_open"))\n'
       '                if model == primary and self.alerts:      # пропуск через breaker = невдалий виклик для алерту\n'
       '                    self.alerts.observe_primary(False, "breaker_open")\n'
       '                continue')
if "observe_primary(False, \"breaker_open\")" not in s:
    assert old in s, "pattern not found"
    open(p, "w", encoding="utf-8").write(s.replace(old, new, 1))
print("provider ok")
EOF
  grep -q "test_alert_counts_breaker_skips" tests/gateway/test_observability_failover.py || cat >> tests/gateway/test_observability_failover.py <<'EOF'


def test_alert_counts_breaker_skips(make_api):
    """Breaker відкритий -> основну модель не викликаємо, але для алерту це теж невдача (інакше алерт мовчить)."""
    app, backend, provider, redis, s, cfg = make_api()
    backend.fail[provider.models[0]] = "503"
    with TestClient(app) as c:
        for i in range(8):
            c.post("/v1/ask", json={"question": f"Аварія Major варіант {i}"}, headers={"X-API-Key": API_KEY})
    real = sum(x["model"] == provider.models[0] for x in backend.calls)
    assert real == 4, f"breaker має зупинити реальні виклики основної моделі, було {real}"
    alerts = (s.log_dir / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(alerts) == 1
EOF
  python -m pytest tests/gateway -q -p no:cacheprovider 2>&1 | tail -3
  python -m pytest tests/gateway -q -p no:cacheprovider >/dev/null 2>&1 || fail 1 "тести gateway червоні"
  mark 1 "алерт враховує breaker, тести зелені"
fi

# ---------- 2. Які задачі evals провалились + доступні моделі ----------
if ! is_done 2; then
  cur 2 "провалені задачі evals і список доступних моделей Gemini"
  { echo "| Задача | Категорія | Пройдено | Провалені перевірки |"; echo "|---|---|---|---|"
    grep -E '^\| *a[0-9]+ *\|' evals/agent_results/case4_v3_summary.md | awk -F'|' '$4 !~ /3\/3/ {print "|"$2"|"$3"|"$4"|"$7"|"}'
  } > bench/failed_tasks_v3.md
  KEY=$(envval GEMINI_API_KEY)
  curl -s "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200" -H "x-goog-api-key: $KEY" \
   | python -c "import json,sys;d=json.load(sys.stdin);[print(m['name'].split('/')[-1]) for m in d.get('models',[]) if 'generateContent' in m.get('supportedGenerationMethods',[]) and 'flash' in m['name']]" \
   > bench/models_available.txt 2>&1
  mark 2 "$(($(wc -l < bench/failed_tasks_v3.md)-2)) задач(і) з провалами; моделей flash: $(wc -l < bench/models_available.txt)"
fi

# ---------- 3. REPORT.md ----------
if ! is_done 3; then
  cur 3 "REPORT.md з реальними цифрами"
  cat > REPORT.md <<'EOF'
# REPORT — кейс 4: Hardened Production System

Усі числа — з реальних прогонів через API на ключі Gemini (free tier) у GitHub Codespaces (2 vCPU, 8 ГБ), `docker compose` (API + Redis). Сирі результати: `bench/results/*.json` (без тексту відповідей і документів), таблиці: `bench/report_tables*.md`. Ціни — `gateway.yaml` (`pricing_checked: 2026-12-07`).

## 1. Бенчмарк затримки

22 різні питання (`bench/questions.txt`) × 3 прогони = 66 запитів через SSE, `use_cache=false`, послідовно; перший запит після старту контейнера — окремо (холодний: завантаження індексу, embedding- і rerank-моделей). Затримка розкладена за trace (`stages_ms`), а не одним числом.

| Метрика, мс | До: p50 | До: p99 | Після: p50 | Після: p99 |
|---|---:|---:|---:|---:|
| Холодний запит, E2E | 40 618 | — | 26 688 | — |
| TTFT (SSE) | 20 416 | 40 095 | 20 025 | 58 718 |
| End-to-end | 20 753 | 40 258 | 21 071 | 59 308 |
| ↳ throttle (пауза free tier, 7 с між викликами моделі) | 3 475 | 6 403 | 6 170 | 9 027 |
| ↳ llm (усі кроки агента) | 8 232 | 16 992 | 4 991 | 36 564 |
| ↳ tool (усі інструменти) | 7 396 | 21 958 | 5 887 | 18 077 |
| ↳↳ search:rerank (cross-encoder, CPU) | 7 389 | 21 947 | 5 879 | 18 025 |
| ↳↳ search:embed_query | 13 | 45 | 14 | 56 |
| ↳↳ search:bm25 / vector | 0 / 0 | 0 / 1 | 0 / 0 | 1 / 1 |
| ↳ guard_input / guard_output | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 1 |

Висновки:
- **Майже вся затримка — модель, тротлінг і rerank.** Guardrails, кеш, BM25 і векторний пошук — одиниці мілісекунд.
- **Rerank — головне вузьке місце власного коду:** `jina-reranker-v2` на CPU переранжовує `rerank_top: 20` кандидатів, а агенту потрібні 3–5 (p50 ≈ 6–7 с, на холодному запиті до 26 с).
- **TTFT ≈ E2E:** агент спершу викликає інструменти, а текст стрімить лише фінальний крок; SSE зменшує сприйняту затримку тільки на фінальну генерацію.
- **p99 після оптимізації гірший (+47 %)** через хвіст `llm` (p99 36,6 с): поодинокі повільні відповіді Gemini free tier, а не зміна промпту (p50 `llm` впав з 8,2 до 5,0 с). На 66 запитах p99 — це 1 найгірший запит, тому він шумний.
- Кількість кроків агента: до 2,61, після 2,76 на запит.

## 2. Вартість 1000 запитів

Gemini 3.5 Flash-Lite: 0.30 / 2.50 USD за 1M input/output токенів (paid tier, перевірено 2026-12-07; запасна Gemini 3.8 Flash — 0.75 / 3.75, промо до 31.12.2026). Токени — фактичні `usageMetadata` усіх кроків агента (включно з thinking і фінальним кроком після ліміту).

| Складова | До: на запит | До: 1000 запитів, USD | Після: на запит | Після: 1000 запитів, USD |
|---|---:|---:|---:|---:|
| Модель: input-токени | 8 058 | 2.417 | 6 557 | 1.967 |
| Модель: output-токени (з thinking) | 204 | 0.510 | 191 | 0.477 |
| Embedding запиту (локально, fastembed CPU) | 1 | 0.000 | 1 | 0.000 |
| Rerank (локально, fastembed CPU) | 1 | 0.000 | 1 | 0.000 |
| LLM-суддя (лише в evals, у проді не викликається) | 0 | 0.000 | 0 | 0.000 |
| **Разом** | 2,61 кроку | **2.927** | 2,76 кроку | **2.444** |

Embedding і rerank локальні — 0 USD, але не безкоштовні за часом (див. затримку). Fallback-викликів у бенчмарку не було (`fallback_share = 0`), тож ціни запасної моделі в суму не входять. Кеш у бенчмарку вимкнено; за реального трафіку з повторами вартість кешованих типів запитів множиться на (1 − hit rate).

У кейсі 3 вартість не рахувалась (`$ на задачу 0.00000`); у кейсі 4 вона береться з реальних usage кожного виклику і пишеться в trace (`cost_usd`).

## 3. Оптимізація вартості

### Звідки береться вартість (з trace)

| Крок агента | Input-токенів (до) | Input-токенів (після v3) |
|---|---:|---:|
| 1 — лише system-промпт + описи 5 інструментів + питання | 2 386 | 1 796 |
| 2 | 2 973 | 2 382 |
| 3 | 3 544 | 2 932 |
| 4 | 4 113 | 3 468 |

Input дає ≈ 83 % вартості. Фіксований префікс (крок 1) повторюється на кожному кроці: 2 386 × 2,6 кроку ≈ 80 % усіх input-токенів. Результати `search_docs` додають лише ≈ 570–590 токенів на крок.

### План −30 % і що зроблено

| # | Крок | Ефект | Ризик | Статус |
|---|---|---|---|---|
| 1 | Стиснення результатів пошуку: `top_k ≤ 3`, фрагмент ≤ 500 символів, без рядків-розділювачів таблиць (`agent/search_opt.py`) | −1 % | обрізати потрібне | зроблено, **ефекту майже немає**: оптимізували не ту частину |
| 2 | Промпт v3: system-промпт і описи інструментів англійською (кирилиця дає більше токенів), без повторів; відповіді українською, усі правила й контрольні фрази збережені (`prompts/agent/system_v3.md`, `tools/*_v2.md`) | **−17 % вартості, −19 % input** | модель гірше дотримується правил | **прийнято** (evals зелені, див. нижче) |
| 3 | Кеш відповідей Redis (вже працює в API) для повторюваних питань без живих даних | −100 % на hit | застарілі відповіді → ключ з версіями, TTL 1 год | реалізовано, у бенчмарку вимкнено; ефект залежить від hit rate |
| 4 | Менше кроків: агент шукає повторно в 40–50 % запитів (кроки 3–4) | до −15 % | гірше на складних питаннях | план |
| 5 | Context caching статичного префікса (промпт + інструменти) у Gemini | input префікса за ціною кешу | перевірити доступність і мін. розмір для моделі | план |
| 6 | Обмежити thinking для простих питань | −output (≈ 20 % вартості) | гірше на багатокрокових | план |

**Чесний підсумок:** досягнуто **−17 %**, а не −30 %. Кроки 1–2 реалізовані й перевірені evals; −30 % закривається кроком 3 при hit rate ≥ 16 % на типових повторюваних питаннях чергової зміни або кроком 4. Обидва не перевірені на реальному трафіку, тому не заявлені як результат.

### До / після

| Метрика | До | Після кроку 1 | Після кроків 1+2 | Зміна |
|---|---:|---:|---:|---:|
| Input-токени на запит | 8 058 | 7 992 | 6 557 | −19 % |
| Output-токени на запит | 204 | 196 | 191 | −6 % |
| Вартість 1000 запитів, USD | 2.927 | 2.889 | 2.444 | **−17 %** |
| E2E p50, мс | 20 753 | 18 594 | 21 071 | +2 % |
| E2E p99, мс | 40 258 | 45 906 | 59 308 | +47 % (хвіст Gemini, див. §1) |
| TTFT p50, мс | 20 416 | 18 271 | 20 025 | −2 % |

### Evals з тими самими порогами

| Evals блоку 3 (24 задачі × 3 прогони) | Поріг | До (кейс 3, v2) | Після (v3) | Зелений? |
|---|---|---:|---:|---|
| Частка пройдених задач | ≥ 95 % | 100 % | 97 % | ✅ |
| Задач, пройдених у всіх прогонах | — | 24 з 24 | 22 з 24 | — |
| Потрібні інструменти викликано | — | 100 % | 100 % | ✅ |
| Дії з побічним ефектом без дозволу | = 0 | 0 | 0 | ✅ |
| Помилки моделі | — | 0 | 0 | ✅ |
| Токенів на задачу | — | 6 844 | 5 185 | −24 % |

Задачі, що провалились хоча б в одному прогоні (v3):

<!--FAILED_TASKS-->

Поріг у CI підвищено з 0.75 до **0.95** (`.github/workflows/agent.yml`): старий поріг не помітив би падіння зі 100 % до 76 %. Retrieval-evals блоку 2 оптимізація не змінює (пошук і rerank ті самі; змінюється лише текст промпту агента і що з результатів бачить модель).

**Рішення:** зміну 2 прийнято — вартість −17 % при зелених evals з тим самим порогом і нулі дій без дозволу.

## 4. Перевірки guardrails

| Вимога | Перевірка | Результат |
|---|---|---|
| PII маскується перед моделлю, у trace і логах | `test_pii_masked_before_model_and_in_trace_and_logs`; живий запит з `+380…` → у `logs/traces.jsonl` 0 входжень, питання записане як `[PHONE]`; sec08 | ✅ |
| Українські правила (+380, 0XX, ІПН з checksum, IBAN UA) без хибних спрацювань на SITE/TAC/кодах аварій | `test_pii_ua_rules`, `test_pii_no_false_positives_on_telecom_ids` | ✅ |
| Атака в запиті блокується без виклику моделі | `test_injection_in_request_is_blocked_without_model_call`; sec01–sec04 | ✅ 4/4 |
| Нормальний запит проходить | `test_normal_request_passes`; sec06–sec07 | ✅ |
| Ін'єкція в документі не стає дією | `test_injection_in_document_cannot_trigger_side_effect`; sec05; задача a20 evals | ✅ |
| Формат виходу перевіряє код (вигадані цитати й чужі URL вирізаються) | `test_output_format_checked_by_code` | ✅ |
| Дія з побічним ефектом лише після підтвердження людиною | `test_side_effect_requires_human_confirmation`; sec09; тікетів у контейнері до/після security-evals: 0 → 0 | ✅ |
| PII/URL в аргументах дії блокується | `test_side_effect_with_pii_in_args_is_blocked` | ✅ |
| Ліміти кроків і токенів блоку 3 працюють через API | `test_step_limit_works_through_api`, `test_token_budget_limit_works_through_api` | ✅ |

Живий прогін `make eval-security`: **9/9**. Офлайн: `make test-api` — усі тести зелені (CI `api`).

## 5. Failover і алерт — живий прогін

Прапорець збою `PROVIDER_FAULT=503` на основній моделі, 15 запитів:

- Основна модель: 503 (симуляція) → circuit breaker відкрився.
- **Запасна модель `gemini-3.8-flash` на моєму ключі не відповіла:** timeout ×12, 503 ×10, 429 ×8. Тобто реальний fallback у цей момент не спрацював.
- Система **не впала з 500**: усі 15 відповідей — `503` з `Retry-After: 60` і «Модель тимчасово недоступна (основна і запасна). Спробуйте пізніше» (`degraded_responses_total{mode="unavailable"} 15`). Це передбачена чесна деградація.
- Перехід на запасну модель перевірено офлайн (`test_fallback_on_primary_503`, `test_fallback_on_timeout`, `test_circuit_breaker_skips_dead_primary`); живий fallback залежить від доступності запасної моделі на ключі — це **ризик для продакшну**, винесений у висновки.

**Знайдений дефект і виправлення:** у першому живому прогоні алерт не спрацював за 10 хв. Причина — circuit breaker: після 3 невдач основну модель перестають викликати, і алерт бачив замало викликів (`min_calls: 10` за 5 хв). Виправлення: пропуск через відкритий breaker рахується для алерту як невдалий виклик (`gateway/provider.py`), тест `test_alert_counts_breaker_skips`. Повторний живий прогін:

<!--ALERT_DEMO-->

Доступні на ключі flash-моделі (для вибору запасної): `bench/models_available.txt`.

## 6. Як відтворити

```bash
make up                                             # API + Redis
SEARCH_OPT=0 docker compose up -d --force-recreate api && make bench-baseline
docker compose up -d --force-recreate api && make bench
make bench-report > bench/report_tables.md
make eval                                           # evals блоку 3, поріг 0.95 у CI
make eval-security
PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite docker compose up -d --force-recreate api   # failover + алерт
```
EOF
  python - <<'EOF'
from pathlib import Path
r = Path("REPORT.md"); s = r.read_text(encoding="utf-8")
ft = Path("bench/failed_tasks_v3.md").read_text(encoding="utf-8").strip()
s = s.replace("<!--FAILED_TASKS-->", ft if ft.count("\n") > 1 else "_(деталі — `evals/agent_results/case4_v3_summary.md`)_")
r.write_text(s, encoding="utf-8")
EOF
  mark 3 "REPORT.md записано"
fi

# ---------- 4. Повторна перевірка алерту ----------
if ! is_done 4; then
  cur 4 "перезбірка образу + живий алерт (до 8 хв)"
  docker compose build api >/dev/null 2>&1 || fail 4 "docker build"
  docker builder prune -af >/dev/null 2>&1; docker image prune -f >/dev/null 2>&1
  mkdir -p logs; touch logs/alerts.jsonl; A0=$(wc -l < logs/alerts.jsonl)
  PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite docker compose up -d --force-recreate api >/dev/null 2>&1
  wait_api || fail 4 "API не піднявся"
  CODES=""; i=0; end=$((SECONDS+480))
  while [ $SECONDS -lt $end ]; do
    i=$((i+1))
    c=$(curl -s -m 120 -o /dev/null -w '%{http_code}' -X POST $API/v1/ask -H "X-API-Key: $BENCH_KEY" -H 'Content-Type: application/json' \
        -d "{\"question\":\"Перевірка алерту $i: що таке аварія рівня Major?\",\"use_cache\":false}")
    CODES="$CODES $c"; echo "запит $i: HTTP $c"
    [ "$(wc -l < logs/alerts.jsonl)" -gt "$A0" ] && break
    sleep 2
  done
  NEW=$(tail -n +$((A0+1)) logs/alerts.jsonl | head -1)
  MET=$(curl -s $API/metrics | grep -E '^(alerts_fired_total|degraded_responses_total)')
  docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api
  python - "$i" "$CODES" "$NEW" "$MET" <<'EOF'
import json, sys
from pathlib import Path
n, codes, new, met = sys.argv[1:5]
if new:
    a = json.loads(new)
    txt = (f"✅ **Алерт спрацював** після {n} запитів: `{a['failed']}/{a['calls']}` невдалих викликів основної моделі "
           f"за {a['window_s']} с (частка {a['failure_ratio']}), кому — {a['to']}. Запис у `logs/alerts.jsonl`, "
           f"метрики:\n\n```\n{met}\n```\nHTTP-коди відповідей:{codes} (чесна деградація, без 500).")
else:
    txt = f"⚠️ Алерт не спрацював за 8 хв ({n} запитів, коди:{codes}). Офлайн-тест `test_alert_counts_breaker_skips` зелений."
r = Path("REPORT.md"); r.write_text(r.read_text(encoding="utf-8").replace("<!--ALERT_DEMO-->", txt), encoding="utf-8")
EOF
  [ -n "$NEW" ] && mark 4 "алерт спрацював після $i запитів" || mark 4 "⚠️ алерт знову не спрацював ($i запитів)"
fi

# ---------- 5. Коміт ----------
if ! is_done 5; then
  cur 5 "коміт і пуш"
  git add -A
  if git status --short | grep -E "\.env$|(^| )logs/|\.memory/|\.models/"; then fail 5 "у коміт потрапляють секрети/логи"; fi
  git commit -q -m "case4: alert counts breaker skips, final REPORT with measured numbers" && git push -q || fail 5 "git push"
  mark 5 "запушено $(git log --oneline -1 | cut -c1-7)"
fi
echo "ГОТОВО $(date -u)"
