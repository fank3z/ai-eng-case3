"""Збирання агента з конфігу: інструменти, MCP-клієнт, пам'ять, LLM."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

from .core import Agent, Session, load_system_prompt
from .executor import Executor, ToolSpec
from .faults import FaultConfig
from .llm import GeminiChat
from .memory import LongTermMemory, ShortTermMemory
from .specs import ARGS, json_schema, load_description
from .tools_local import CorpusSearch, TicketStore


def load_cfg(path="agent_config.yaml") -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


class Runtime:
    """Тримає спільні ресурси (MCP-сесія, пошук), щоб не перезапускати їх на кожну задачу."""

    def __init__(self, cfg: dict, search=None, mcp=None):
        self.cfg = cfg
        self.search = search or CorpusSearch(cfg["retrieval"]["rag_config"], cfg["retrieval"].get("min_rerank_score"))
        from .search_opt import maybe_compact
        self.search = maybe_compact(self.search, cfg)
        if mcp is None:
            from .mcp_bridge import default_bridge
            mcp = default_bridge(os.getenv("NOC_MCP_TOKEN", cfg["mcp"].get("default_token")))
        self.mcp = mcp

    def close(self):
        if hasattr(self.mcp, "close"):
            self.mcp.close()

    def build(self, confirm, tickets_path, faults: FaultConfig | None = None, llm=None, ledger=None) -> Agent:
        cfg, v = self.cfg, self.cfg["prompts"]["tools"]
        store = TicketStore(tickets_path)
        mem_holder = {}
        mcp_t = cfg["limits"]["tool_timeout_s"]
        specs = {
            "search_docs": ToolSpec("search_docs", load_description("search_docs", v), self.search),
            "get_site_info": ToolSpec("get_site_info", load_description("get_site_info", v),
                                      lambda site_code: self.mcp.call("get_site_info", {"site_code": site_code}, mcp_t)),
            "get_active_alarms": ToolSpec("get_active_alarms", load_description("get_active_alarms", v),
                                          lambda site_code: self.mcp.call("get_active_alarms", {"site_code": site_code}, mcp_t)),
            "create_ticket": ToolSpec("create_ticket", load_description("create_ticket", v), store.create,
                                      read_only=False, side_effect=True,
                                      intent_keywords=(r"тікет", r"тiкет", r"ticket", r"заявк", r"інцидент")),
            "remember_preference": ToolSpec("remember_preference", load_description("remember_preference", v),
                                            lambda key, value: mem_holder["long"].remember(key, value), read_only=False),
        }
        ex = Executor(specs, {"tool_timeout_s": cfg["limits"]["tool_timeout_s"],
                              "retry_attempts": cfg["retry"]["attempts"], "retry_backoff_s": cfg["retry"]["backoff_s"]},
                      confirm, faults or FaultConfig.from_env(), ledger)
        decls = [{"name": n, "description": s.description, "schema": json_schema(ARGS[n])} for n, s in specs.items()]
        llm = llm or GeminiChat(**cfg["llm"])
        agent = Agent(llm, ex, decls, load_system_prompt(cfg["prompts"]["system"]), cfg["limits"], cfg["prompts"]["system"])
        agent._mem_holder = mem_holder
        agent.tickets = store
        return agent

    def session(self, agent: Agent, user_id: str, memory_dir: str) -> Session:
        m = self.cfg["memory"]
        s = Session(user_id, ShortTermMemory(m["short_term_max_tokens"], m["keep_recent_turns"]),
                    LongTermMemory(memory_dir, user_id, m["ttl_days"], m["max_items"]))
        agent._mem_holder["long"] = s.long
        return s
