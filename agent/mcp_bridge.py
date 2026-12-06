"""MCP-клієнт: тримає stdio-сесію з MCP-сервером у фоновому потоці і дає синхронний call()."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class McpBridge:
    def __init__(self, command: str, args: list[str], env: dict | None = None, start_timeout: float = 30):
        self.params = StdioServerParameters(command=command, args=args, env={**os.environ, **(env or {})})
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self.session: ClientSession | None = None
        self.tools: list[dict] = []
        self._err: Exception | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(start_timeout):
            raise RuntimeError("MCP-сервер не відповів за відведений час")
        if self._err:
            raise RuntimeError(f"MCP-сервер не запустився: {self._err}")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self):
        self._stop = asyncio.Event()
        try:
            async with stdio_client(self.params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    self.session = s
                    lst = await s.list_tools()
                    self.tools = [{"name": t.name, "description": t.description, "schema": t.inputSchema} for t in lst.tools]
                    self._ready.set()
                    await self._stop.wait()
        except Exception as e:  # pragma: no cover
            self._err = e
            self._ready.set()

    def call(self, name: str, args: dict, timeout: float = 20) -> dict:
        fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(name, args), self.loop)
        res = fut.result(timeout=timeout)
        if getattr(res, "structuredContent", None):
            sc = res.structuredContent
            return sc["result"] if set(sc) == {"result"} else sc
        text = "".join(getattr(c, "text", "") for c in res.content)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"error": "tool_failed" if res.isError else "bad_tool_response", "message": text[:500]}

    def close(self):
        if self._stop is not None:
            self.loop.call_soon_threadsafe(self._stop.set)
            self._thread.join(timeout=5)


def default_bridge(token: str | None = None) -> McpBridge:
    env = {"NOC_MCP_TOKEN": token} if token else {}
    return McpBridge(sys.executable, ["-m", "mcp_server.server"], env)
