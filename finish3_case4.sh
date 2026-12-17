#!/usr/bin/env bash
# Кейс 4, частина 3: запасна модель gemini-3.8-flash (429 квоти) -> gemini-3.5-flash; живий failover; коміт.
#   Запуск: bash finish3_case4.sh 2>&1 | tee finish3_case4.log      (~5 хв)
set -u
cd "$(dirname "$0")"
API=http://localhost:8000
wait_api(){ for _ in $(seq 1 72); do curl -fs $API/readyz >/dev/null 2>&1 && return 0; sleep 5; done; return 1; }
BENCH_KEY=$(python -c "import json,re;s=open('.env',encoding='utf-8').read();k=json.loads(re.search(r'^API_KEYS=(.*)$',s,re.M).group(1));print(next(x for x,v in k.items() if v.get('client')=='bench'))")
unset PROVIDER_FAULT PROVIDER_FAULT_MODELS

echo "== 1. gateway.yaml / README"
python - <<'EOF'
import re
from pathlib import Path
g = Path("gateway.yaml"); s = g.read_text(encoding="utf-8")
s = re.sub(r"^  - \{name: gemini-3\.8-flash, provider: gemini\}.*$",
           "  - {name: gemini-3.5-flash, provider: gemini}      # запасна; 3.8-flash на free tier давала 429/503/timeout (живий тест 2026-12-17)",
           s, count=1, flags=re.M)
if "gemini-3.5-flash: {" not in s:
    s = re.sub(r"^(  gemini-3\.8-flash: \{.*\}.*)$",
               r"\1\n  gemini-3.5-flash: {input: 1.50, output: 9.00}       # standard tier, перевірено 2026-12-17 (OpenRouter / Gate.AI; звірити з ai.google.dev)",
               s, count=1, flags=re.M)
g.write_text(s, encoding="utf-8")
r = Path("README.md"); t = r.read_text(encoding="utf-8")
t = t.replace("P2[Gemini 3.8 Flash]", "P2[Gemini 3.5 Flash]")
t = t.replace("(\\$0.75/\\$3.75 проти \\$0.30/\\$2.50)", "(\\$1.50/\\$9.00 проти \\$0.30/\\$2.50 — у 5 разів дорожча за input і в 3,6 раза за output)")
r.write_text(t, encoding="utf-8")
rp = Path("REPORT.md"); u = rp.read_text(encoding="utf-8")
u = u.replace("запасна Gemini 3.8 Flash — 0.75 / 3.75, промо до 31.12.2026",
              "запасна Gemini 3.5 Flash — 1.50 / 9.00 (3.8 Flash на free tier повертала 429, замінено)")
rp.write_text(u, encoding="utf-8")
EOF
grep -n "gemini-3.5-flash" gateway.yaml
python -m pytest tests/gateway -q -p no:cacheprovider 2>&1 | tail -1

echo "== 2. перезбірка + живий failover (основна «лежить»)"
docker compose build api >/dev/null 2>&1 && docker builder prune -af >/dev/null 2>&1; docker image prune -f >/dev/null 2>&1
PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite docker compose up -d --force-recreate api >/dev/null 2>&1
wait_api || { echo "API не піднявся"; exit 1; }
OUT=bench/failover_demo.txt; echo "PROVIDER_FAULT=503 на gemini-3.5-flash-lite; запасна gemini-3.5-flash" > $OUT
for i in 1 2 3; do
  curl -s -m 180 -X POST $API/v1/ask -H "X-API-Key: $BENCH_KEY" -H 'Content-Type: application/json' \
    -d "{\"question\":\"Failover $i: який час реакції на аварію рівня Major?\",\"use_cache\":false}" -w '\nHTTP %{http_code}\n' > /tmp/fo.txt
  python - "$i" >> $OUT <<'EOF'
import json, sys
raw = open("/tmp/fo.txt", encoding="utf-8").read().rsplit("\n", 2)
code = raw[-2] if len(raw) > 1 else "?"
try:
    d = json.loads(raw[0]); print(f"запит {sys.argv[1]}: {code} fallback={d.get('fallback')} models={d.get('models')} cost_usd={d['usage']['cost_usd']} | {d['answer'][:120]!r}")
except Exception:
    print(f"запит {sys.argv[1]}: {code} {raw[0][:200]}")
EOF
done
curl -s $API/metrics | grep -E '^provider_fallback_total' >> $OUT
cat $OUT
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api && echo "API повернуто в норму"

echo "== 3. REPORT + коміт"
python - <<'EOF'
from pathlib import Path
r = Path("REPORT.md"); s = r.read_text(encoding="utf-8")
demo = Path("bench/failover_demo.txt").read_text(encoding="utf-8")
block = ("\n### Повторний прогін після заміни запасної моделі на `gemini-3.5-flash`\n\n"
         "Перевірка доступності на ключі (по 1 запиту): `gemini-3.5-flash` 200 (11,7 с), `gemini-2.5-flash` 404, "
         "`gemini-3.8-flash` 429 (квота free tier вичерпана — звідси провал першого прогону).\n\n```\n" + demo + "```\n")
if "Повторний прогін після заміни" not in s:
    s = s.replace("Доступні на ключі flash-моделі", block + "\nДоступні на ключі flash-моделі")
r.write_text(s, encoding="utf-8")
EOF
git add -A
if git status --short | grep -E "\.env$|(^| )logs/|\.memory/|\.models/"; then echo "СТОП: секрети/логи в коміті"; exit 1; fi
git commit -q -m "case4: fallback model gemini-3.5-flash (3.8-flash 429 on free tier), live failover demo" && git push -q && git log --oneline -1
