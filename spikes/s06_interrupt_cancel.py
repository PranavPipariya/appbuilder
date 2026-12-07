"""Spikes 6 + 12 (A#7): interrupt_on + SQLite checkpointer survive a process restart;
cancelling mid-tool-call leaves a dangling call that the next run patches.
"""

import asyncio
import sqlite3
import tempfile
from pathlib import Path

from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from _fake import ScriptedModel, ai, call

db = Path(tempfile.mkdtemp(prefix="s06-")) / "checkpoints.sqlite"
deployed: list[str] = []


@tool
def deploy(target: str) -> str:
    """Deploy the app."""
    deployed.append(target)
    return f"deployed to {target}"


@tool
async def slow_check(name: str) -> str:
    """A long-running check."""
    await asyncio.sleep(30)
    return "finished"


results = {}
cfg = {"configurable": {"thread_id": "p1"}}

# --- process 1: hits the interrupt and "exits"
m1 = ScriptedModel(script=[ai("", call("deploy", target="fly")), ai("deploy finished")])
if (cp := SqliteSaver(sqlite3.connect(db, check_same_thread=False))):
    a1 = create_deep_agent(model=m1, tools=[deploy], interrupt_on={"deploy": True}, checkpointer=cp)
    out = a1.invoke({"messages": [{"role": "user", "content": "ship it"}]}, cfg)
    results["interrupt pauses before the tool runs"] = "__interrupt__" in out and deployed == []

# --- process 2: fresh agent + fresh connection, same db, resumes with approval
m2 = ScriptedModel(script=[ai("deploy finished")])
if (cp := SqliteSaver(sqlite3.connect(db, check_same_thread=False))):
    a2 = create_deep_agent(model=m2, tools=[deploy], interrupt_on={"deploy": True}, checkpointer=cp)
    out = a2.invoke(Command(resume={"decisions": [{"type": "approve"}]}), cfg)
    results["resume after restart runs the approved tool once"] = deployed == ["fly"]
    results["conversation continues after resume"] = out["messages"][-1].content == "deploy finished"


# --- cancel mid tool call, then continue
async def cancel_then_continue():
    cfg2 = {"configurable": {"thread_id": "p2"}}
    async with AsyncSqliteSaver.from_conn_string(str(db)) as cp:
        m = ScriptedModel(script=[ai("", call("slow_check", name="e2e"))])
        a = create_deep_agent(model=m, tools=[slow_check], checkpointer=cp)
        task = asyncio.create_task(a.ainvoke({"messages": [{"role": "user", "content": "verify"}]}, cfg2))
        await asyncio.sleep(1.0)
        task.cancel()  # the user pressed Esc
        try:
            await task
        except asyncio.CancelledError:
            pass
        st = await a.aget_state(cfg2)
        msgs = st.values["messages"]
        dangling = isinstance(msgs[-1], AIMessage) and msgs[-1].tool_calls and not any(isinstance(x, ToolMessage) for x in msgs)
        results["cancel leaves state at the dangling tool call"] = bool(dangling)

        m3 = ScriptedModel(script=[ai("ok, stopped")])
        a3 = create_deep_agent(model=m3, tools=[slow_check], checkpointer=cp)
        await a3.ainvoke({"messages": [{"role": "user", "content": "never mind, continue"}]}, cfg2)
        seen = m3.seen[-1]
        patched = [x for x in seen if isinstance(x, ToolMessage)]
        print("patched tool message:", patched[0].content[:100] if patched else None)
        results["next run patches the dangling call"] = len(patched) == 1


asyncio.run(cancel_then_continue())
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
