#!/usr/bin/env bash
# Кейс 4, фінал: живе демо чесної деградації через stale-кеш + чесний текст про fallback у REPORT + коміт.
#   Запуск: bash finish5_case4.sh 2>&1 | tee finish5_case4.log     (~3 хв)
set -u
cd "$(dirname "$0")"
API=http://localhost:8000
wait_api(){ for _ in $(seq 1 72); do curl -fs $API/readyz >/dev/null 2>&1 && return 0; sleep 5; done; return 1; }
KEY=$(python -c "import json,re;s=open('.env',encoding='utf-8').read();k=json.loads(re.search(r'^API_KEYS=(.*)$',s,re.M).group(1));print(next(x for x,v in k.items() if v.get('client')=='bench'))")
unset PROVIDER_FAULT PROVIDER_FAULT_MODELS
Q='{"question":"Що вважається аварією рівня Major?"}'
ask(){ curl -s -m 200 -X POST $API/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d "$Q" -w '\nHTTP %{http_code} %{time_total}s'; }
show(){ python -c "
import json,sys
raw=sys.stdin.read().rsplit('\n',1); d=json.loads(raw[0]) if raw[0].startswith('{') else {}
print(raw[-1], '| cached=',d.get('cached'),'degraded=',d.get('degraded'),'models=',d.get('models'),'|',repr(d.get('answer',raw[0])[:90]))"; }
OUT=bench/stale_cache_demo.txt

echo "== 1. Моделі працюють: відповідь потрапляє в кеш"
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api || exit 1
{ echo "1) обидві моделі працюють:"; ask | show; } | tee $OUT
echo "== 2. «Протухає» свіжий кеш (лишається stale-копія), обидві моделі лежать"
docker compose exec -T redis sh -c "redis-cli --scan --pattern 'cache:*' | grep -v ':stale$' | xargs -r redis-cli del" >/dev/null
PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS= docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api || exit 1
{ echo "2) обидві моделі 503, те саме питання:"; ask | show
  echo "3) обидві моделі 503, нове питання (кешу немає):"; Q='{"question":"Що робити при аварії VSWR на сайті?"}' ask | show; } | tee -a $OUT
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api && echo "API повернуто в норму"

echo "== 3. REPORT + коміт"
python - <<'EOF'
from pathlib import Path
r = Path("REPORT.md"); s = r.read_text(encoding="utf-8")
s = s.replace("### Діагностика і виправлення fallback", "### Діагностика fallback і обмеження free tier")
demo = Path("bench/stale_cache_demo.txt").read_text(encoding="utf-8")
add = """
**Підсумок failover наживо.** Після виправлень trace показує: основна модель — 2 × 503 за 0 с (симуляція), запасна `gemini-3.5-flash` — timeout 60 с і повтор 46 с, далі спрацьовує загальний ліміт запиту 120 с → **503 «спробуйте пізніше» + `Retry-After`, жодного 500**. Тобто на безкоштовному ключі запасна модель з повним промптом агента та інструментами не вкладається в ліміт часу; у першому прогоні перший крок агента на ній пройшов (5,0 с), тож перехід як механізм працює. Сам перехід, закріплення моделі в межах запиту і breaker перевірено офлайн (`test_fallback_on_primary_503`, `test_fallback_on_timeout`, `test_circuit_breaker_skips_dead_primary`, `test_fallback_model_is_pinned_for_rest_of_request`). **Ризик для продакшну:** живий fallback вимагає paid tier або швидшої запасної моделі; до того система деградує чесно.

### Чесна деградація через stale-кеш (живий прогін)

```
""" + demo + """```

Коли обидві моделі лежать, повторюване питання отримує збережену відповідь (`degraded: stale_cache`, HTTP 200), а нове — 503 з `Retry-After`, не 500.
"""
if "Підсумок failover наживо" not in s:
    s = s.replace("\nДоступні на ключі flash-моделі", add + "\nДоступні на ключі flash-моделі", 1)
r.write_text(s, encoding="utf-8")
print("REPORT ok")
EOF
git add -A
if git status --short | grep -E "\.env$|(^| )logs/|\.memory/|\.models/"; then echo "СТОП: секрети/логи в коміті"; exit 1; fi
git commit -q -m "case4: live stale-cache degradation demo, honest failover summary in REPORT" && git push -q && git log --oneline -1
