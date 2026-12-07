"""Spike 7: v3 streaming gives the UI what it needs — ordered events, tool calls,
subagent namespaces, interrupts, and an abort handle (for Esc).
"""

import asyncio
from collections import Counter

from deepagents import create_deep_agent
from langchain_core.tools import tool

from _fake import ScriptedModel, ai, call


@tool
def run_checks(suite: str) -> str:
    """Run a check suite."""
    return f"{suite}: 3 passed"


@tool
def deploy(target: str) -> str:
    """Deploy."""
    return "deployed"


async def main():
    from langgraph.checkpoint.memory import InMemorySaver

    sub = ScriptedModel(label="verifier", script=[ai("", call("run_checks", suite="e2e")), ai("verdict: pass")])
    main_m = ScriptedModel(label="main", script=[ai("", call("task", description="verify", subagent_type="verifier")), ai("", call("deploy", target="fly")), ai("done")])
    agent = create_deep_agent(
        model=main_m, tools=[deploy], checkpointer=InMemorySaver(), interrupt_on={"deploy": True},
        subagents=[{"name": "verifier", "description": "verifies", "model": sub, "tools": [run_checks]}],
    )
    methods, namespaces, seqs, tool_calls = Counter(), set(), [], []
    run = await agent.astream_events({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "t"}}, version="v3")
    async for ev in run:
        methods[ev["method"]] += 1
        ns = tuple(ev["params"]["namespace"])
        namespaces.add(ns[0].split(":")[0] if ns else "root")
        seqs.append(ev.get("seq"))
        data = ev["params"]["data"]
        if ev["method"] == "messages":
            msg = data[0] if isinstance(data, (list, tuple)) else data
            for tc in getattr(msg, "tool_calls", None) or []:
                tool_calls.append((ns[0].split(":")[0] if ns else "root", tc["name"]))
    interrupted = await run.interrupted()
    print("methods:", dict(methods))
    print("namespaces:", sorted(namespaces))
    print("tool calls seen:", tool_calls)
    print("interrupted:", interrupted)
    results = {
        "events arrive with monotonic seq": all(isinstance(s, int) for s in seqs) and seqs == sorted(seqs),
        "subagent events carry their own namespace": len(namespaces) > 1,
        "tool calls visible from root and subagent": ("root", "task") in tool_calls and any(n != "root" and t == "run_checks" for n, t in tool_calls),
        "interrupt surfaces on the run stream": interrupted,
        "abort handle exists (Esc)": hasattr(run, "abort"),
    }
    for k, ok in results.items():
        print(("PASS" if ok else "FAIL"), k)
    return all(results.values())


raise SystemExit(0 if asyncio.run(main()) else 1)
