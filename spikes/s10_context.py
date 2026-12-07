"""Spikes 10 + 11 (A#8): forced low-threshold summarization keeps injected state intact,
and a >20k-token tool result is offloaded with a preview the model can read back.
"""

import tempfile
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.middleware.summarization import _DeepAgentsSummarizationMiddleware
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.tools import tool

from _fake import ScriptedModel, ai, call

LEDGER = "<ledger v=7>I-01 approved: users only see their own habits</ledger>"


class LedgerInjection(AgentMiddleware):
    """Append the ledger after the stable system prefix on every model call."""

    def wrap_model_call(self, request, handler):
        base = request.system_message.content if request.system_message else ""
        text = base if isinstance(base, str) else "".join(b.get("text", "") for b in base)
        return handler(request.override(system_message=SystemMessage(content=text + "\n\n" + LEDGER)))


@tool
def noisy(i: int) -> str:
    """Returns a medium-size log."""
    return f"log {i}: " + ("lorem ipsum dolor sit amet " * 60)


@tool
def huge() -> str:
    """Returns a very large build log."""
    return "\n".join(f"line {n}: " + "x" * 80 for n in range(1200)) + "\nFINAL-ERROR: TS2304 cannot find name 'habit'"


results = {}
root = Path(tempfile.mkdtemp(prefix="s10-"))

# ---- spike 10: forced summarization
backend = FilesystemBackend(root_dir=root / "fs10", virtual_mode=True)
summarizer_model = ScriptedModel(label="summarizer", script=[ai("SUMMARY: ran noisy checks 0-9, all fine.")] * 5)
summ = _DeepAgentsSummarizationMiddleware(summarizer_model, backend=backend, trigger=("tokens", 2500), keep=("messages", 4))
steps = [ai("", call("noisy", i=i)) for i in range(10)] + [ai("done")]
main = ScriptedModel(label="main", script=steps)
agent = create_deep_agent(model=main, tools=[noisy], backend=backend, middleware=[summ, LedgerInjection()])
agent.invoke({"messages": [{"role": "user", "content": "run the checks"}]})

summarized = any("SUMMARY:" in str(m.content) for call_msgs in main.seen for m in call_msgs)
ledger_every_call = all(any(LEDGER in str(m.content) for m in msgs if isinstance(m, SystemMessage)) for msgs in main.seen)
offloaded = list((root / "fs10").rglob("*.md"))
print(f"model calls={len(main.seen)} summarized={summarized} ledger on every call={ledger_every_call} history files={[p.name for p in offloaded]}")
results["summarization fires at low threshold"] = summarized and len(summarizer_model.seen) >= 1
results["injected ledger survives every call"] = ledger_every_call
results["evicted history kept on disk"] = bool(offloaded)

# ---- spike 11: large result offload
backend11 = FilesystemBackend(root_dir=root / "fs11", virtual_mode=True)


def read_back(msgs):
    tm = [m for m in msgs if isinstance(m, ToolMessage)][-1]
    import re
    path = re.search(r"(/\S*large_tool_results\S*)", tm.content)
    return ai("", call("read_file", file_path=path.group(1).rstrip(".:,`'\""), offset=1190, limit=20)) if path else ai("no path found")


main11 = ScriptedModel(label="main11", script=[ai("", call("huge")), read_back, ai("done")])
agent11 = create_deep_agent(model=main11, tools=[huge], backend=backend11)
agent11.invoke({"messages": [{"role": "user", "content": "build"}]})
first = [m for m in main11.seen[1] if isinstance(m, ToolMessage)][-1].content
last = [m for m in main11.seen[2] if isinstance(m, ToolMessage)][-1].content
print("offloaded message (first 160 chars):", first[:160].replace("\n", " "))
print(f"offloaded message length={len(first)} chars vs original ~{1200*90} chars")
results["huge result replaced by path + preview"] = len(first) < 6000 and "large_tool_results" in first
results["model can read the tail back"] = "FINAL-ERROR" in last

for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
