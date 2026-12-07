"""Spike 1: real models through ChatOpenRouter — deepagents tool calling on the dev models,
and structured Verdict output on the dev verifier and the showcase verifier candidates.
"""

import time
from typing import Literal

from deepagents import create_deep_agent
from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy, ToolStrategy
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from _real import METER, model

DEV = []  # passed in run 1; skipped to save credit
VERIFIERS = ["openai/gpt-5.6-terra", "google/gemini-3.1-pro-preview"]


@tool
def run_suite(name: str) -> str:
    """Run a named check suite and return its raw result."""
    return {"static": "tsc: 0 errors; lint: 0 errors", "e2e": "AC-01 pass; AC-02 FAIL expected streak 0 got 3; AC-02n pass"}[name]


class CheckResult(BaseModel):
    id: str
    passed: bool
    symptom: str | None = Field(default=None, description="One line describing the failure, if failed")


class Verdict(BaseModel):
    sha: str
    overall: Literal["pass", "fail"]
    checks: list[CheckResult]


results = {}
for name in DEV:
    m = model(name, temperature=0)
    agent = create_deep_agent(model=m, tools=[run_suite], system_prompt="You are a careful verifier. Use tools; be brief.")
    t0 = time.time()
    out = agent.invoke({"messages": [{"role": "user", "content": "Run the 'static' suite and then the 'e2e' suite, then tell me in one line which check failed."}]})
    calls = [m for m in out["messages"] if isinstance(m, ToolMessage) and m.name == "run_suite"]
    final = out["messages"][-1].content
    final = final if isinstance(final, str) else str(final)
    print(f"[{name}] {time.time()-t0:.1f}s tool calls={len(calls)} final={final[:120]!r}")
    results[f"{name}: deepagents tool loop"] = len(calls) >= 2 and "AC-02" in final

PROMPT = ("Commit abc123. Raw results: AC-01 pass; AC-02 FAIL expected streak 0 got 3; AC-02n pass. "
          "Return the Verdict. overall is fail if any check failed.")
for name in VERIFIERS:
    for strat_name, strat in (("provider", ProviderStrategy(Verdict)), ("tool", ToolStrategy(Verdict))):
        try:
            t0 = time.time()
            agent = create_agent(model=model(name, temperature=0, max_tokens=1500), tools=[], response_format=strat)
            v = agent.invoke({"messages": [{"role": "user", "content": PROMPT}]})["structured_response"]
            ok = isinstance(v, Verdict) and v.overall == "fail" and v.sha == "abc123" and any(c.id == "AC-02" and not c.passed for c in v.checks)
            print(f"[{name} / {strat_name}] {time.time()-t0:.1f}s ok={ok} {v.model_dump() if isinstance(v, Verdict) else v}")
        except Exception as e:
            ok = False
            print(f"[{name} / {strat_name}] ERROR {type(e).__name__}: {str(e)[:200]}")
        results[f"{name}: Verdict via {strat_name} strategy"] = ok

print("\ncost rows:")
for r in METER.rows:
    print(f"  {r['model']:<45} in={r['in']:>6} cached={r['cached']:>6} out={r['out']:>5} ${r['usd']:.5f}")
print(f"TOTAL ${METER.total:.4f}")
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
