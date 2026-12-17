# Кейс 4 (підключено з Makefile: include case4.mk)
API ?= http://localhost:8000
KEY ?= bench-key-change-me
.PHONY: up run-dev test-api bench bench-baseline bench-report eval-security demo-fault
up:             ## сервіс + Redis (кейс 4)
	mkdir -p logs && docker compose up --build
run-dev:        ## без Docker (потрібен локальний Redis)
	uvicorn gateway.app:app --reload --port 8000
test-api:
	python -m pytest tests/gateway -q
bench:          ## після перезапуску API (холодний запит міряється окремо)
	python -u scripts/bench.py --api $(API) --key $(KEY) --label optimized --runs 3
bench-baseline: ## API запущено з SEARCH_OPT=0
	python -u scripts/bench.py --api $(API) --key $(KEY) --label baseline --runs 3
bench-report:
	python scripts/bench_report.py bench/results/baseline.json bench/results/optimized.json
eval-security:
	python scripts/eval_security.py --api $(API) --key $(KEY)
demo-fault:     ## основна модель «лежить»: failover + алерт
	PROVIDER_FAULT=503 PROVIDER_FAULT_MODELS=gemini-3.5-flash-lite docker compose up --build
