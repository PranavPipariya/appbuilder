"""Phase 1 unit tests: no Docker, no network."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from appbuilder.orchestrator import SteeringQueue
from appbuilder.redact import Redactor
from appbuilder.trace import BudgetGuard, CacheBreakpoints, Tracer, TraceMiddleware
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


def test_redactor_known_values_and_patterns():
    r = Redactor()
    r.add("BETTER_AUTH_SECRET", "a1b2c3d4e5f6")
    s = r.text("secret=a1b2c3d4e5f6 key=sk-or-v1-" + "x" * 40 + " db=postgres://app:hunter2pw@db:5432/app")
    assert "a1b2c3d4e5f6" not in s and "[redacted:BETTER_AUTH_SECRET]" in s
    assert "sk-or-v1-x" not in s and "hunter2pw" not in s and "postgres://app:[redacted]@db" in s


def _req(model_name, messages, system="stable prefix"):
    class R(SimpleNamespace):
        def override(self, **kw):
            return R(**{**self.__dict__, **kw})
    return R(model=SimpleNamespace(model_name=model_name), messages=messages, system_message=SystemMessage(content=system))


def test_cache_breakpoints_anthropic_only_and_skip_dynamic_and_empty():
    cb = CacheBreakpoints()
    msgs = [HumanMessage(content="build me a habit tracker"),
            AIMessage(content="", tool_calls=[{"name": "ls", "args": {}, "id": "c1"}]),
            ToolMessage(content="a\nb", tool_call_id="c1"),
            HumanMessage(content="<ledger/>", additional_kwargs={"appbuilder_dynamic": True})]
    out = cb._mark(_req("anthropic/claude-haiku-5.5", msgs))
    assert out.system_message.content[-1]["cache_control"] == {"type": "ephemeral"}
    marked = [i for i, m in enumerate(out.messages) if isinstance(m.content, list) and any("cache_control" in b for b in m.content)]
    assert marked == [2]  # last non-dynamic message with text; the empty AI message is skipped
    assert out.messages[3].content == "<ledger/>"
    untouched = cb._mark(_req("deepseek/deepseek-v4-flash", msgs))
    assert untouched.messages is msgs or untouched.messages == msgs


def test_trace_and_budget_interrupt(tmp_path):
    tracer = Tracer(harness_dir=tmp_path)
    model = ScriptedModel(script=[ai("one"), ai("two")])
    budget = BudgetGuard(tracer, lambda: 0.5)
    agent = create_agent(model=model, middleware=[TraceMiddleware(tracer, "orchestrator"), budget], checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t"}}
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]}, cfg)
    rows = [json.loads(l) for l in (tracer.run_dir / "trace.jsonl").read_text().splitlines()]
    assert rows[0]["type"] == "model_call" and rows[0]["role"] == "orchestrator"
    tracer._totals["usd"] = 0.6  # pretend the turn has spent past the cap
    out = agent.invoke({"messages": [{"role": "user", "content": "again"}]}, cfg)
    assert out["__interrupt__"][0].value == {"type": "budget", "spent": 0.6, "cap": 0.5}
    out = agent.invoke(Command(resume={"raise_to": 1.0}), cfg)
    assert out["messages"][-1].content == "two"


def test_steering_injected_before_next_model_call():
    steering = SteeringQueue()
    seen = {}

    def first(msgs):
        steering.push("use blue, not green")  # the user types while the tool runs
        return ai("", call("noop"))

    def second(msgs):
        seen["msgs"] = msgs
        return ai("ok")

    from langchain_core.tools import tool

    @tool
    def noop() -> str:
        """Does nothing."""
        return "done"

    agent = create_agent(model=ScriptedModel(script=[first, second]), tools=[noop], middleware=[steering])
    agent.invoke({"messages": [{"role": "user", "content": "go"}]})
    texts = [m.content for m in seen["msgs"] if isinstance(m, HumanMessage)]
    assert any("use blue, not green" in t for t in texts)
    assert steering.applied == ["use blue, not green"] and not steering.pending


def test_workspace_create_commit_dirty(tmp_path):
    p = Project.create("My App!", root=tmp_path)
    assert p.slug == "my-app" and p.dirty_files() == []
    assert oct((p.harness / "secrets.env").stat().st_mode)[-3:] == "600"
    assert "BETTER_AUTH_SECRET" in p.secrets()
    (p.app / "src" / "app" / "page.tsx").write_text("changed")
    assert p.dirty_files() == ["src/app/page.tsx"]
    sha = p.commit_turn("turn 1")
    assert sha and p.dirty_files() == [] and p.commit_turn("noop") is None
    assert Project.create("My App!", root=tmp_path).slug == "my-app-2"
    assert {x.slug for x in Project.list(root=tmp_path)} == {"my-app", "my-app-2"}
