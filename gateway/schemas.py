from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(..., min_length=2, max_length=2000, description="Питання інженера")
    session_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_-]{4,64}$",
                                      description="Для діалогу з пам'яттю. Сесійні запити не кешуються")
    use_cache: bool = True


class Source(BaseModel):
    doc_id: str


class PendingAction(BaseModel):
    action_id: str
    tool: str
    args: dict
    confirm_url: str


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    steps: int = 0


class AskResponse(BaseModel):
    answer: str
    trace_id: str
    sources: list[str] = []
    cached: bool = False
    degraded: Optional[Literal["stale_cache"]] = None
    models: list[str] = []
    fallback: bool = False
    stop_reason: Optional[str] = None
    blocked: Optional[str] = None
    pii_masked: list[str] = []
    guardrails: list[str] = []
    pending_actions: list[PendingAction] = []
    usage: Usage = Usage()
    stages_ms: dict = {}


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[str] = Field(..., min_length=1, max_length=20)


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed", "lost"]
    progress: int = 0
    total: int = 0
    results: list[dict] = []
    error: Optional[str] = None


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{4,64}$")
    rating: Literal[-1, 1]
    correction: Optional[str] = Field(None, max_length=500)
