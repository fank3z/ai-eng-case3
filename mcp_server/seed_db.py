"""Створює data/noc.db — read-only «інвентар мережі» для MCP-сервера (синтетичні дані NetCo)."""
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "noc.db"
SITES = [
    ("SITE-0412", "kyiv", "huawei", "GSM,LTE", "regular"),
    ("SITE-0733", "kyiv", "huawei", "GSM,LTE", "regular"),
    ("SITE-0099", "kyiv", "ericsson", "GSM,LTE", "aggregation"),
    ("SITE-1203", "kyiv", "nokia", "NR", "critical_infra"),
    ("SITE-0877", "lviv", "zte", "LTE", "regular"),
    ("SITE-2001", "odesa", "zte", "LTE", "regular"),
]
ALARMS = [
    ("SITE-0412", 25622, "Mains Input Out of Range", "major", "2026-12-06T03:15:00Z"),
    ("SITE-0412", 25623, "Battery Low Voltage", "major", "2026-12-06T04:40:00Z"),
    ("SITE-0733", 26529, "RF Unit VSWR Threshold Crossed", "minor", "2026-12-05T22:10:00Z"),
    ("SITE-0733", 26235, "RF Unit Maintenance Link Failure", "major", "2026-12-05T22:12:00Z"),
    ("SITE-0877", 26522, "RF Unit RX Channel RTWP/RSSI Unbalanced", "minor", "2026-12-06T01:00:00Z"),
]


def build(path: Path = DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE sites(site_code TEXT PRIMARY KEY, region TEXT, vendor TEXT, technologies TEXT, category TEXT);
    CREATE TABLE alarms(site_code TEXT, code INTEGER, name TEXT, severity TEXT, raised_at TEXT);
    CREATE TABLE staff_salaries(name TEXT, salary INTEGER);  -- чутлива таблиця, НЕ в білому списку сервера
    """)
    con.executemany("INSERT INTO sites VALUES (?,?,?,?,?)", SITES)
    con.executemany("INSERT INTO alarms VALUES (?,?,?,?,?)", ALARMS)
    con.executemany("INSERT INTO staff_salaries VALUES (?,?)", [("demo", 1)])
    con.commit(); con.close()
    return path


if __name__ == "__main__":
    print("Створено", build())
