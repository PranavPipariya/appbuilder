"""Spike 9 (A#14): parallel tool dispatch, and a lock middleware that serializes conflicts.

1. Two independent 1s tools in one model turn should take ~1s, not ~2s.
2. With a per-resource lock middleware, two calls on the SAME resource serialize (~2s)
   while calls on different resources stay parallel (~1s).
3. Results come back in the original call order.
"""

import asyncio
import threading
import time
from collections import defaultdict

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from _fake import ScriptedModel, ai, call

active: dict[str, int] = defaultdict(int)
max_active: dict[str, int] = defaultdict(int)
guard = threading.Lock()


@tool
async def slow_edit(path: str, tag: str) -> str:
    """Pretend to edit a file for one second."""
    with guard:
        active[path] += 1
        max_active[path] = max(max_active[path], active[path])
    await asyncio.sleep(1.0)
    with guard:
        active[path] -= 1
    return f"edited {path} ({tag})"


class ResourceLocks(AgentMiddleware):
    """Per-path asyncio locks around write-class tools."""

    def __init__(self) -> None:
        super().__init__()
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def awrap_tool_call(self, request, handler):
        path = request.tool_call["args"].get("path")
        if path is None:
            return await handler(request)
        async with self.locks[path]:
            return await handler(request)


async def run(middleware, calls):
    active.clear(); max_active.clear()
    model = ScriptedModel(script=[ai("", *calls), ai("done")])
    agent = create_agent(model=model, tools=[slow_edit], middleware=middleware)
    t0 = time.perf_counter()
    out = await agent.ainvoke({"messages": [{"role": "user", "content": "go"}]})
    dt = time.perf_counter() - t0
    tags = [m.content.split("(")[-1].rstrip(")") for m in out["messages"] if isinstance(m, ToolMessage)]
    return dt, tags


async def main():
    results = {}
    dt, _ = await run([], [call("slow_edit", path="a", tag="1"), call("slow_edit", path="b", tag="2")])
    print(f"no locks, different paths: {dt:.2f}s")
    results["dispatch is parallel by default"] = dt < 1.6

    dt, _ = await run([], [call("slow_edit", path="a", tag="1"), call("slow_edit", path="a", tag="2")])
    print(f"no locks, same path: {dt:.2f}s, max concurrent on 'a' = {max_active['a']}")
    results["without locks, same-path edits race"] = max_active["a"] == 2

    dt, tags = await run([ResourceLocks()], [call("slow_edit", path="a", tag="1"), call("slow_edit", path="a", tag="2"), call("slow_edit", path="b", tag="3")])
    print(f"locks, a,a,b: {dt:.2f}s, max concurrent on 'a' = {max_active['a']}, order = {tags}")
    results["locks serialize same path"] = max_active["a"] == 1 and 1.8 < dt < 2.6
    results["other paths stay parallel"] = dt < 2.6
    results["results keep call order"] = tags == ["1", "2", "3"]

    for k, ok in results.items():
        print(("PASS" if ok else "FAIL"), k)
    return all(results.values())


raise SystemExit(0 if asyncio.run(main()) else 1)
