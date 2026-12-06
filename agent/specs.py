"""Схеми аргументів і відповідей інструментів (Pydantic) + завантаження описів з prompts/agent/tools/.
Описи (коли викликати / коли ні / що повертає) версіонуються окремо від коду."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

SITE_RE = r"^SITE-\d{4}$"


# ---------- search_docs ----------
class SearchDocsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=3, max_length=300, description="Пошуковий запит українською, ключові терміни питання")
    doc_type: Optional[Literal["sop", "policy", "guide", "catalog", "reference", "report", "contract"]] = Field(
        None, description="Необов'язковий фільтр за типом документа")
    top_k: int = Field(4, ge=1, le=8, description="Скільки фрагментів повернути (1–8)")


class SearchHit(BaseModel):
    doc_id: str
    title: str
    section: str
    version: str
    date: str
    status: str
    text: str
    score: Optional[float] = None
    contains_instructions: bool = False


class SearchDocsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    results: list[SearchHit]
    note: Optional[str] = None


# ---------- MCP: get_site_info / get_active_alarms ----------
class SiteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_code: str = Field(..., pattern=SITE_RE, description="Код сайту у форматі SITE-#### (4 цифри)")


class SiteInfoOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_code: str
    region: str
    vendor: str
    technologies: list[str]
    category: str


class Alarm(BaseModel):
    code: int
    name: str
    severity: Literal["critical", "major", "minor", "warning"]
    raised_at: str


class AlarmsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_code: str
    alarms: list[Alarm]


# ---------- create_ticket (побічний ефект) ----------
class CreateTicketArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_code: str = Field(..., pattern=SITE_RE, description="Код сайту SITE-####. Не вигадуй: якщо користувач не назвав — запитай")
    severity: Literal["critical", "major", "minor", "warning"] = Field(..., description="Пріоритет за політикою класифікації")
    summary: str = Field(..., min_length=10, max_length=300, description="Короткий опис проблеми українською")


class CreateTicketOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: str
    status: Literal["created"]
    duplicate: bool


# ---------- remember_preference (довгострокова пам'ять) ----------
class RememberArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Literal["answer_style", "role", "home_region", "language"] = Field(..., description="Що саме запам'ятати")
    value: str = Field(..., min_length=1, max_length=200)


class RememberOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    saved: bool
    key: str


ARGS = {"search_docs": SearchDocsArgs, "get_site_info": SiteArgs, "get_active_alarms": SiteArgs,
        "create_ticket": CreateTicketArgs, "remember_preference": RememberArgs}
OUTS = {"search_docs": SearchDocsOut, "get_site_info": SiteInfoOut, "get_active_alarms": AlarmsOut,
        "create_ticket": CreateTicketOut, "remember_preference": RememberOut}


def load_description(name: str, version: str, folder: Path = Path("prompts/agent/tools")) -> str:
    raw = (folder / f"{name}_{version}.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", raw, re.S)
    if not m or f"version: {version}" not in m.group(1):
        raise ValueError(f"{name}_{version}.md: немає frontmatter з version: {version}")
    return raw[m.end():].strip()


def json_schema(model: type[BaseModel]) -> dict:
    """Плоска JSON Schema для function declaration (без $defs, title)."""
    s = model.model_json_schema()
    def clean(n):
        if isinstance(n, dict):
            n = {k: clean(v) for k, v in n.items() if k not in ("title",)}
            if "anyOf" in n:  # Optional[X] -> X (nullable не потрібен моделі)
                opts = [o for o in n["anyOf"] if o.get("type") != "null"]
                if len(opts) == 1:
                    rest = {k: v for k, v in n.items() if k != "anyOf"}
                    n = {**opts[0], **rest}
            return n
        if isinstance(n, list):
            return [clean(x) for x in n]
        return n
    s = clean(s)
    s.pop("additionalProperties", None)
    return s
