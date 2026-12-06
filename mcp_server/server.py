"""MCP-сервер «noc-data»: read-only доступ до інвентарю мережі та активних аварій.

Безпека:
- лише 2 вузькі інструменти, фіксовані параметризовані запити; жодного довільного SQL, shell чи читання файлів;
- БД відкривається в режимі read-only (sqlite URI mode=ro); білий список таблиць: sites, alarms;
- валідація вхідних даних (формат SITE-####);
- права за токеном клієнта (NOC_MCP_TOKEN): сайти чужого регіону -> {"error":"forbidden","code":403};
- кожен виклик пишеться в журнал аудиту (stderr; stdout зайнятий протоколом MCP).
Запуск: python -m mcp_server.server   (stdio-транспорт; агент запускає його сам)."""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
from pathlib import Path

import yaml
from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("NOC_DB_PATH", ROOT / "data" / "noc.db"))
ACCESS = yaml.safe_load((Path(__file__).parent / "access.yaml").read_text(encoding="utf-8"))["tokens"]
SITE_RE = re.compile(r"^SITE-\d{4}$")
ALLOWED_TABLES = {"sites", "alarms"}

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s AUDIT %(message)s")
audit = logging.getLogger("audit")
mcp = FastMCP("noc-data")


def _caller() -> dict | None:
    return ACCESS.get(os.getenv("NOC_MCP_TOKEN", ""))


def _query(table: str, sql: str, params: tuple) -> list[sqlite3.Row]:
    if table not in ALLOWED_TABLES:                       # білий список (захист від помилок у коді)
        raise PermissionError(f"table {table} not allowed")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)   # read-only на рівні SQLite
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _check(site_code: str):
    """Повертає (caller, region) або dict з помилкою."""
    caller = _caller()
    if caller is None:
        return {"error": "unauthorized", "code": 401, "message": "Невідомий або відсутній токен клієнта."}
    if not isinstance(site_code, str) or not SITE_RE.match(site_code):
        return {"error": "invalid_arguments", "code": 400, "message": "site_code має бути у форматі SITE-#### (4 цифри)."}
    rows = _query("sites", "SELECT region FROM sites WHERE site_code = ?", (site_code,))
    if not rows:
        return {"error": "not_found", "code": 404, "message": f"Сайт {site_code} не знайдено в інвентарі."}
    region = rows[0]["region"]
    if region not in caller["regions"]:
        audit.info("DENY group=%s site=%s region=%s", caller["group"], site_code, region)
        return {"error": "forbidden", "code": 403, "message":
                f"Немає доступу: сайт {site_code} належить регіону '{region}', а група '{caller['group']}' "
                f"має доступ лише до {caller['regions']}."}
    return caller


@mcp.tool()
def get_site_info(site_code: str) -> dict:
    """Паспорт сайту з інвентарю: регіон, вендор, технології, категорія. Лише читання. site_code: SITE-####."""
    c = _check(site_code)
    if "error" in c:
        return c
    r = _query("sites", "SELECT site_code, region, vendor, technologies, category FROM sites WHERE site_code = ?",
               (site_code,))[0]
    audit.info("OK get_site_info group=%s site=%s", c["group"], site_code)
    return {"site_code": r["site_code"], "region": r["region"], "vendor": r["vendor"],
            "technologies": r["technologies"].split(","), "category": r["category"]}


@mcp.tool()
def get_active_alarms(site_code: str) -> dict:
    """Активні аварії сайту (код, назва, пріоритет, час появи). Лише читання. site_code: SITE-####."""
    c = _check(site_code)
    if "error" in c:
        return c
    rows = _query("alarms", "SELECT code, name, severity, raised_at FROM alarms WHERE site_code = ? ORDER BY raised_at",
                  (site_code,))
    audit.info("OK get_active_alarms group=%s site=%s n=%d", c["group"], site_code, len(rows))
    return {"site_code": site_code, "alarms": [dict(r) for r in rows]}


def main():
    if not DB_PATH.exists():
        from .seed_db import build
        build(DB_PATH)
    mcp.run()


if __name__ == "__main__":
    main()
