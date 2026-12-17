#!/bin/sh
# Старт контейнера: індекс блоку 2 і БД MCP блоку 3 будуються з репозиторію, якщо їх ще немає (чистий checkout).
set -e
INDEX_DIR=$(python -c "import yaml;c=yaml.safe_load(open('config.yaml'));print(c['paths']['index'])")
if [ ! -d "$INDEX_DIR/structure" ]; then echo "[entry] будую індекс: ${INDEX_CMD:-make reindex}"; ${INDEX_CMD:-make reindex}; fi
if [ ! -f data/noc.db ]; then echo "[entry] будую data/noc.db"; ${DB_CMD:-make db}; fi
exec uvicorn gateway.app:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-graceful-shutdown 20
