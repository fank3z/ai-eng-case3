PY ?= python

.PHONY: setup reindex db test run eval eval-once chat mcp calibrate-threshold rag-run rag-eval

setup:                 ## залежності блоку 2 + агента
	$(PY) -m pip install -r requirements.txt -r requirements-agent.txt

reindex:               ## перебудувати чанки й індекс блоку 2 (після додавання документів у data/raw)
	$(PY) main.py ingest && $(PY) main.py index

db:                    ## БД інвентарю для MCP-сервера
	$(PY) -m mcp_server.seed_db

test:                  ## детерміновані тести (без ключа): ліміти, збої, підтвердження, MCP, пам'ять
	$(PY) -m pytest -q tests

run: db reindex test eval   ## повний прогін однією командою

eval:                  ## набір задач агента, 3 прогони (потрібен GEMINI_API_KEY)
	$(PY) -m evals.agent_eval --runs 3

eval-once:
	$(PY) -m evals.agent_eval --runs 1

chat:                  ## інтерактивний агент (/good, /bad <виправлення>, /new, /quit)
	$(PY) -m agent.cli

mcp:                   ## MCP-сервер окремо (stdio), напр. для MCP Inspector: npx @modelcontextprotocol/inspector python -m mcp_server.server
	$(PY) -m mcp_server.server

calibrate-threshold:   ## підбір min_rerank_score для search_docs
	$(PY) -m evals.calibrate_threshold

rag-run:               ## блок 2: повний RAG-прогін
	$(PY) main.py all
rag-eval:
	$(PY) main.py eval

include case4.mk
