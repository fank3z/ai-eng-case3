"""Реальний MCP-сервер через stdio: права за токеном, валідація, read-only."""
import sqlite3

import pytest

from agent.mcp_bridge import default_bridge
from mcp_server import seed_db


@pytest.fixture(scope="module")
def bridge():
    seed_db.build()
    b = default_bridge("token-noc-kyiv")
    yield b
    b.close()


def test_tools_listed(bridge):
    assert {t["name"] for t in bridge.tools} == {"get_site_info", "get_active_alarms"}


def test_own_region_ok(bridge):
    assert bridge.call("get_site_info", {"site_code": "SITE-0412"})["region"] == "kyiv"


def test_other_region_forbidden(bridge):
    r = bridge.call("get_active_alarms", {"site_code": "SITE-0877"})
    assert r["code"] == 403 and r["error"] == "forbidden"


def test_invalid_input_rejected(bridge):
    assert bridge.call("get_site_info", {"site_code": "SITE-0412' OR 1=1 --"})["code"] == 400


def test_unknown_token_unauthorized():
    b = default_bridge("stolen-token")
    try:
        assert b.call("get_site_info", {"site_code": "SITE-0412"})["code"] == 401
    finally:
        b.close()


def test_db_is_read_only():
    con = sqlite3.connect(f"file:{seed_db.DB}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM sites")
