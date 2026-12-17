#!/usr/bin/env bash
# Кейс 4, частина 4: швидкий і стабільний fallback.
#  1) після переходу на запасну модель решта кроків запиту йде одразу на неї (не смикаємо мертву основну);
#  2) для запасної моделі — свій таймаут (60 с) і thinking_level=low;
#  3) тест + живий failover + коміт.        Запуск: bash finish4_case4.sh 2>&1 | tee finish4_case4.log
set -u
cd "$(dirname "$0")"
API=http://localhost:8000
wait_api(){ for _ in $(seq 1 72); do curl -fs $API/readyz >/dev/null 2>&1 && return 0; sleep 5; done; return 1; }
BENCH_KEY=$(python -c "import json,re;s=open('.env',encoding='utf-8').read();k=json.loads(re.search(r'^API_KEYS=(.*)$',s,re.M).group(1));print(next(x for x,v in k.items() if v.get('client')=='bench'))")
unset PROVIDER_FAULT PROVIDER_FAULT_MODELS
git stash list >/dev/null

echo "== 1. код"
python - <<'EOF' || { echo "ПАТЧ НЕ ЗАСТОСОВАНО — нічого не змінено"; git checkout -- gateway gateway.yaml; exit 1; }
import re
from pathlib import Path

def sub(path, old, new, marker):
    p = Path(path); s = p.read_text(encoding="utf-8")
    if marker in s:
        return
    assert old in s, f"{path}: не знайдено {old[:60]!r}"
    p.write_text(s.replace(old, new, 1), encoding="utf-8")

P = "gateway/provider.py"
sub(P, 'SKIP_SIG = "skip_thought_signature_validator"',
       'SKIP_SIG = "skip_thought_signature_validator"\nTHINKING: dict = {}   # model -> thinkingLevel (з gateway.yaml)', "THINKING: dict")
sub(P, "    def _body(self, system, contents, tools, mode):\n",
       "    def _body(self, system, contents, tools, mode, model=None):\n", "mode, model=None):")
sub(P, '             "generationConfig": {"temperature": 0.0}}\n',
       '             "generationConfig": {"temperature": 0.0}}\n'
       '        if model in THINKING:\n'
       '            b["generationConfig"]["thinkingConfig"] = {"thinkingLevel": THINKING[model]}\n', "if model in THINKING")
p = Path(P); s = p.read_text(encoding="utf-8")
s = s.replace("json=self._body(system, contents, tools, mode),", "json=self._body(system, contents, tools, mode, model),")
p.write_text(s, encoding="utf-8")
sub(P, '        self.models = [m["name"] for m in settings["models"]]\n',
       '        self.models = [m["name"] for m in settings["models"]]\n'
       '        self.model_timeout = {m["name"]: m["timeout_s"] for m in settings["models"] if m.get("timeout_s")}\n'
       '        THINKING.update({m["name"]: m["thinking_level"] for m in settings["models"] if m.get("thinking_level")})\n',
       "self.model_timeout")
sub(P, '                    timeout = self.s["provider"]["timeout_s"]\n',
       '                    timeout = self.model_timeout.get(model, self.s["provider"]["timeout_s"])\n',
       "self.model_timeout.get(model")

A = "gateway/async_agent.py"
sub(A, "    fallback = False\n", "    fallback = False\n    pinned = None          # після fallback решта кроків — одразу на робочу модель\n", "pinned = None")
sub(A, 'res = await provider.call(system, contents, agent.tools, "AUTO", trace, stream_cb, loop_deadline)\n',
       'res = await provider.call(system, contents, agent.tools, "AUTO", trace, stream_cb, loop_deadline, pinned=pinned)\n'
       '        if res.fallback_from:\n'
       '            pinned = res.model\n', "pinned=pinned)")
s = Path(A).read_text(encoding="utf-8")
s = s.replace('"NONE", trace, stream_cb, None)', '"NONE", trace, stream_cb, None, pinned=pinned)')
Path(A).write_text(s, encoding="utf-8")

G = Path("gateway.yaml"); g = G.read_text(encoding="utf-8")
g = re.sub(r"^  - \{name: gemini-3\.5-flash, provider: gemini\}",
           "  - {name: gemini-3.5-flash, provider: gemini, timeout_s: 60, thinking_level: low}", g, count=1, flags=re.M)
G.write_text(g, encoding="utf-8")
print("patch ok")
EOF

grep -q "test_fallback_model_is_pinned_for_rest_of_request" tests/gateway/test_observability_failover.py || cat >> tests/gateway/test_observability_failover.py <<'EOF'


def test_fallback_model_is_pinned_for_rest_of_request(make_api):
    """Основна лежить: після переходу на запасну наступні кроки запиту не смикають основну знову."""
    app, backend, provider, redis, s, cfg = make_api()
    provider.breaker_failures = 10**6            # без breaker — перевіряємо саме закріплення в межах запиту
    backend.fail[provider.models[0]] = "503"
    with TestClient(app) as c:
        d = c.post("/v1/ask", json={"question": "Що таке аварія рівня Major?"}, headers={"X-API-Key": API_KEY}).json()
    assert d["fallback"] is True and d["usage"]["steps"] == 2
    primary_calls = sum(x["model"] == provider.models[0] for x in backend.calls)
    assert primary_calls == 2, f"основну смикали {primary_calls} рази (лише 1-й крок: спроба + повтор)"


def test_model_specific_timeout_and_thinking():
    from gateway.provider import THINKING, GeminiAsync, ProviderGateway
    from gateway.settings import load_settings
    s = load_settings("gateway.yaml", {})
    pg = ProviderGateway(object(), s)
    backup = pg.models[1]
    assert pg.model_timeout.get(backup) == 60 and THINKING.get(backup) == "low"
    body = GeminiAsync(None, "", 30)._body("sys", [], [], "AUTO", backup)
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert "thinkingConfig" not in GeminiAsync(None, "", 30)._body("sys", [], [], "AUTO", pg.models[0])["generationConfig"]
EOF
python -m pytest tests/gateway -q -p no:cacheprovider 2>&1 | tail -3
python -m pytest tests/gateway -q -p no:cacheprovider >/dev/null 2>&1 || { echo "ТЕСТИ ЧЕРВОНІ — відкат"; git checkout -- gateway gateway.yaml tests/gateway; exit 1; }

echo "== 2. перезбірка + живий failover"
docker compose build api >/dev/null 2>&1 && docker builder prune -af >/dev/null 2>&1; docker image prune -f >/dev/null 2>&1
PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite docker compose up -d --force-recreate api >/dev/null 2>&1
wait_api || { echo "API не піднявся"; exit 1; }
OUT=bench/failover_demo2.txt; echo "Після виправлення: PROVIDER_FAULT=503 на gemini-3.5-flash-lite; запасна gemini-3.5-flash (timeout 60 с, thinking low, закріплення в межах запиту)" > $OUT
for i in 1 2 3; do
  curl -s -m 200 -X POST $API/v1/ask -H "X-API-Key: $BENCH_KEY" -H 'Content-Type: application/json' \
    -d "{\"question\":\"Failover-2 $i: який час реакції на аварію рівня Major?\",\"use_cache\":false}" -w '\nHTTP %{http_code} %{time_total}s\n' > /tmp/fo.txt
  python - "$i" >> $OUT <<'EOF'
import json, sys
raw = open("/tmp/fo.txt", encoding="utf-8").read().rsplit("\n", 2)
code = raw[-2] if len(raw) > 1 else "?"
try:
    d = json.loads(raw[0]); print(f"запит {sys.argv[1]}: {code} fallback={d.get('fallback')} models={d.get('models')} cost_usd={d['usage']['cost_usd']} | {d['answer'][:100]!r}")
except Exception:
    print(f"запит {sys.argv[1]}: {code} {raw[0][:160]}")
EOF
done
cat $OUT
docker compose up -d --force-recreate api >/dev/null 2>&1; wait_api && echo "API повернуто в норму"

echo "== 3. REPORT + коміт"
python - <<'EOF'
from pathlib import Path
r = Path("REPORT.md"); s = r.read_text(encoding="utf-8")
demo = Path("bench/failover_demo2.txt").read_text(encoding="utf-8")
block = ("\n### Діагностика і виправлення fallback\n\n"
         "Trace першого прогону з `gemini-3.5-flash`: 1-й крок агента пройшов на запасній (5,0 с), але на 2-му кроці система "
         "знову пробувала мертву основну (2 × 503), а запасна з thinking за замовчуванням впиралась у таймаут 30 с; запит вичерпав "
         "`request_timeout_s` 120 с → 503. Виправлення (`gateway/provider.py`, `gateway/async_agent.py`, `gateway.yaml`): "
         "(1) після fallback решта кроків запиту одразу йде на робочу модель (заодно не змішується історія двох моделей); "
         "(2) для запасної — власний `timeout_s: 60` і `thinking_level: low`. Тести `test_fallback_model_is_pinned_for_rest_of_request`, "
         "`test_model_specific_timeout_and_thinking`.\n\n```\n" + demo + "```\n")
if "Діагностика і виправлення fallback" not in s:
    s = s.replace("Доступні на ключі flash-моделі", block + "\nДоступні на ключі flash-моделі")
r.write_text(s, encoding="utf-8")
EOF
git add -A
if git status --short | grep -E "\.env$|(^| )logs/|\.memory/|\.models/"; then echo "СТОП: секрети/логи в коміті"; exit 1; fi
git commit -q -m "case4: pin fallback model within request, per-model timeout/thinking, live failover demo 2" && git push -q && git log --oneline -1
