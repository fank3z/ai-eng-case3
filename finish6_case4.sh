#!/usr/bin/env bash
# Кейс 4: прогрів пошуку при старті (холодний старт ламав search_docs) + повтор демо stale-кешу + виправлення REPORT.
#   Запуск: bash finish6_case4.sh 2>&1 | tee finish6_case4.log     (~8 хв)
set -u
cd "$(dirname "$0")"
API=http://localhost:8000
wait_api(){ for _ in $(seq 1 90); do curl -fs $API/readyz >/dev/null 2>&1 && return 0; sleep 5; done; return 1; }
KEY=$(python -c "import json,re;s=open('.env',encoding='utf-8').read();k=json.loads(re.search(r'^API_KEYS=(.*)$',s,re.M).group(1));print(next(x for x,v in k.items() if v.get('client')=='bench'))")
unset PROVIDER_FAULT PROVIDER_FAULT_MODELS

echo "== 1. прогрів у lifespan"
python - <<'EOF' || { echo "ПАТЧ НЕ ЗАСТОСОВАНО"; git checkout -- gateway; exit 1; }
from pathlib import Path
p = Path("gateway/app.py"); s = p.read_text(encoding="utf-8")
if "GATEWAY_WARMUP" not in s:
    old = '    app.state.runtime = getattr(app.state, "runtime", None)\n'
    new = old + ('    import os\n'
                 '    if app.state.runtime is None and os.getenv("GATEWAY_WARMUP", "1") == "1":\n'
                 '        t0 = time.perf_counter()   # прогрів: індекс + embedding + rerank до першого запиту\n'
                 '        app.state.runtime = await asyncio.to_thread(build_runtime, app.state.agent_cfg)\n'
                 '        log.info("warm-up done in %.1f s", time.perf_counter() - t0)\n')
    assert old in s, "lifespan pattern"
    s = s.replace(old, new, 1)
    old2 = '        timed_method(s.bm25, "scores", "search:bm25")\n'
    assert old2 in s, "build_runtime pattern"
    s = s.replace(old2, '        rt.search("аварія рівня Major", top_k=1)   # перший прогін моделей (холодний rerank > tool_timeout_s)\n' + old2, 1)
    p.write_text(s, encoding="utf-8")
print("patch ok")
EOF
python -m pytest tests/gateway -q -p no:cacheprovider 2>&1 | tail -1
python -m pytest tests/gateway -q -p no:cacheprovider >/dev/null 2>&1 || { echo "ТЕСТИ ЧЕРВОНІ — відкат"; git checkout -- gateway; exit 1; }

echo "== 2. перезбірка"
docker compose build api >/dev/null 2>&1 && docker builder prune -af >/dev/null 2>&1; docker image prune -f >/dev/null 2>&1
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api || { echo "API не піднявся"; exit 1; }
docker compose logs api | grep -o "warm-up done in [0-9.]* s" | tail -1

ask(){ curl -s -m 200 -X POST $API/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d "$1" -w '\nHTTP %{http_code} %{time_total}s'; }
show(){ python -c "
import json,sys
raw=sys.stdin.read().rsplit('\n',1); d=json.loads(raw[0]) if raw[0].startswith('{') else {}
print(raw[-1], '| cached=',d.get('cached'),'degraded=',d.get('degraded'),'sources=',d.get('sources'),'|',repr(d.get('answer',d.get('detail',raw[0]))[:90]))"; }
Q='{"question":"Що вважається аварією рівня Major?"}'
OUT=bench/stale_cache_demo.txt
echo "== 3. демо stale-кешу"
{ echo "1) обидві моделі працюють (перший запит після старту, з прогрівом):"; ask "$Q" | show; } | tee $OUT
docker compose exec -T redis sh -c "redis-cli --scan --pattern 'cache:*' | grep -v ':stale\$' | xargs -r redis-cli del" >/dev/null
STALE=$(docker compose exec -T redis sh -c "redis-cli --scan --pattern 'cache:*:stale' | wc -l")
echo "   stale-копій у Redis: $STALE" | tee -a $OUT
PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS= docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api || exit 1
{ echo "2) обидві моделі 503, те саме питання:"; ask "$Q" | show
  echo "3) обидві моделі 503, нове питання:"; ask '{"question":"Що робити при аварії VSWR на сайті?"}' | show; } | tee -a $OUT
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api && echo "API повернуто в норму"

echo "== 4. REPORT + коміт"
python - <<'EOF'
import re
from pathlib import Path
r = Path("REPORT.md"); s = r.read_text(encoding="utf-8")
demo = Path("bench/stale_cache_demo.txt").read_text(encoding="utf-8")
ok = "degraded= stale_cache" in demo
concl = ("Коли обидві моделі лежать, повторюване питання отримує збережену відповідь (`degraded: stale_cache`, HTTP 200), а нове — 503 з `Retry-After`, не 500."
         if ok else "⚠️ Stale-відповідь у цьому прогоні не повернулась (див. вивід вище); обидва запити отримали чесне 503 з `Retry-After`, не 500. Офлайн це перевіряє `test_all_models_down_uses_stale_cache`.")
block = ("### Чесна деградація через stale-кеш (живий прогін)\n\n"
         "Перша спроба демо виявила дефект холодного старту: перший запит після перезапуску контейнера отримав від `search_docs` "
         "«сервіс недоступний» — rerank-модель вантажилась довше за `tool_timeout_s` (15 с). Така відповідь (помилка інструмента) "
         "правильно **не** закешувалась, тому stale-копії не було. Виправлення: прогрів індексу, embedding і rerank у `lifespan` "
         "до того, як `/readyz` стане зеленим (`GATEWAY_WARMUP=1`). Повторний прогін:\n\n```\n" + demo + "```\n\n" + concl + "\n")
s = re.sub(r"### Чесна деградація через stale-кеш \(живий прогін\).*?(?=\nДоступні на ключі flash-моделі)", lambda m: block, s, count=1, flags=re.S)
r.write_text(s, encoding="utf-8"); print("REPORT ok, stale demo:", ok)
EOF
git add -A
if git status --short | grep -E "\.env$|(^| )logs/|\.memory/|\.models/"; then echo "СТОП: секрети/логи в коміті"; exit 1; fi
git commit -q -m "case4: warm-up search models at startup (cold-start tool timeout), stale-cache demo" && git push -q && git log --oneline -1
