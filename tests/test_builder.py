"""Phase 3 builder subagent, LedgerInjection, permissions, steering, interrupts, and /undo (no Docker, no $)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from rich.console import Console

from appbuilder.config import Profile, Settings
from appbuilder.guards import PostEditCheck
from appbuilder.ledger import Ledger, LedgerInjection
from appbuilder.orchestrator import SteeringQueue, build_orchestrator
from appbuilder.stack import Stack
from appbuilder.supervise import BootResult, Supervisor
from appbuilder.trace import BudgetGuard, CacheBreakpoints, Tracer
from appbuilder.ui import Session
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


def test_undo_last_turn_and_memory(tmp_path: Path):
    p = Project.create("undo demo", root=tmp_path)
    assert (p.harness / "memory" / "AGENTS.md").is_file()
    with pytest.raises(RuntimeError, match="initial template"):
        p.undo_last_turn()

    page = p.app / "src" / "app" / "page.tsx"
    orig = page.read_text()
    page.write_text("export default function Home() { return <h1>Turn 1</h1>; }\n")
    with pytest.raises(RuntimeError, match="uncommitted"):
        p.undo_last_turn()

    sha1 = p.commit_turn("turn 1: update home")
    assert sha1 is not None
    reverted_sha, subject, new_head = p.undo_last_turn()
    assert reverted_sha == sha1
    assert subject == "turn 1: update home"
    assert new_head != sha1
    assert page.read_text() == orig
    assert p.dirty_files() == []


def test_ledger_injection_trailing_dynamic_and_cache_safe(tmp_path: Path):
    ledger = Ledger(tmp_path / "intent")
    i1 = ledger.propose(title="Habits CRUD", statement="Users create habits", source="stated")
    ledger.set_status(i1, "approved", by="user")
    contract = tmp_path / "acceptance" / "contract.json"
    contract.parent.mkdir(parents=True)
    contract.write_text(json.dumps({"routes": ["/habits"], "testids": ["habit-input"]}))

    inj = LedgerInjection(ledger, contract_path=contract)
    cb = CacheBreakpoints()
    captured = {}

    class Req(SimpleNamespace):
        def override(self, **kw):
            return Req(**{**self.__dict__, **kw})

    base_msgs = [
        HumanMessage(content="build it"),
        AIMessage(content="", tool_calls=[{"name": "ls", "args": {}, "id": "c1"}]),
        ToolMessage(content="src/", tool_call_id="c1"),
    ]
    req = Req(
        model=SimpleNamespace(model_name="anthropic/claude-haiku-5.5"),
        system_message=SystemMessage(content="stable system prompt"),
        messages=base_msgs,
    )
    out = inj.wrap_model_call(req, lambda r: cb.wrap_model_call(r, lambda r2: captured.setdefault("req", r2)))

    # System prompt untouched by ledger; ledger is trailing dynamic message after cache breakpoint.
    assert "Habits CRUD" not in str(out.system_message.content)
    assert out.system_message.content[-1]["cache_control"] == {"type": "ephemeral"}
    assert len(out.messages) == 4
    assert out.messages[2].content[-1]["cache_control"] == {"type": "ephemeral"}
    dyn = out.messages[3]
    assert dyn.additional_kwargs.get("appbuilder_dynamic") is True
    assert "Habits CRUD" in dyn.content and "/habits" in dyn.content

    # Re-injecting replaces any prior dynamic message instead of accumulating.
    out2 = inj.wrap_model_call(out, lambda r: r)
    assert len(out2.messages) == 4


def test_post_edit_path_normalization():
    assert PostEditCheck._normalize_app_path("/app/src/app/page.tsx") == ("src/app/page.tsx", "/src/app/page.tsx")
    assert PostEditCheck._normalize_app_path("/src/server/notes.ts") == ("src/server/notes.ts", "/src/server/notes.ts")
    assert PostEditCheck._normalize_app_path("/acceptance/a.spec.ts") is None
    assert PostEditCheck._normalize_app_path("/app/README.md") is None


def test_builder_subagent_permissions_memory_steering_and_ledger(tmp_path: Path):
    p = Project.create("habit app", root=tmp_path)
    (p.harness / "hidden" / "h.spec.ts").write_text("secret hidden check")
    (p.harness / "acceptance" / "a.spec.ts").write_text("visible check")
    tracer = Tracer(harness_dir=p.harness)
    exec_log = tracer.run_dir / "exec" / "001-check.log"
    exec_log.parent.mkdir(parents=True)
    exec_log.write_text("tsc clean")
    other_log = tracer.run_dir / "private.log"
    other_log.write_text("not for builder")

    ledger = Ledger(p.harness / "intent")
    i1 = ledger.propose(title="Habits page", statement="Show /habits page", source="stated")
    ledger.set_status(i1, "approved", by="user")

    stack = Stack(p)
    sup = Supervisor(stack, tracer)
    steering = SteeringQueue()
    settings = Settings()
    budget = BudgetGuard(tracer, lambda: 5.0)

    def builder_step1(msgs):
        # User steers while the builder is active!
        steering.push("add a clear heading to the habits page")
        return ai(
            "",
            call("read_file", file_path="/app/src/app/page.tsx"),
            call("read_file", file_path="/acceptance/a.spec.ts"),
            call("read_file", file_path=f"/runs/{tracer.run_id}/exec/001-check.log"),
            call("read_file", file_path="/hidden/h.spec.ts"),
            call("read_file", file_path=f"/runs/{tracer.run_id}/private.log"),
            call("write_file", file_path="/acceptance/tamper.spec.ts", content="nope"),
            call("ledger_flag_conflict", id=i1, conflict="check expects /tasks but ledger says /habits"),
        )

    def builder_step2(msgs):
        return ai(
            "",
            call("edit_file", file_path="/app/src/app/page.tsx", old_string="Template app", new_string="Habit Tracker"),
        )

    builder_m = ScriptedModel(label="builder", script=[builder_step1, builder_step2, ai("built habits page")])
    orch_m = ScriptedModel(
        label="orchestrator",
        script=[
            # Orchestrator cannot write /app or read /hidden
            ai(
                "",
                call("write_file", file_path="/app/src/app/page.tsx", content="bad"),
                call("read_file", file_path="/hidden/h.spec.ts"),
                call("task", description="Implement I-01 Habits page", subagent_type="builder"),
            ),
            ai("Builder finished I-01."),
        ],
    )

    async def run():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, steering, budget,
            Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_m, builder_model=builder_m, post_edit_enabled=False,
            done_gate_enabled=False,
        )
        cfg = {"configurable": {"thread_id": "t1"}}
        return await agent.ainvoke({"messages": [HumanMessage(content="Build the habits page")]}, cfg)

    asyncio.run(run())

    # Orchestrator blocked from writing /app and reading /hidden
    orch_tools = [m.content for m in orch_m.seen[-1] if isinstance(m, ToolMessage)]
    assert "denied" in orch_tools[0].lower()
    assert "denied" in orch_tools[1].lower()

    # Builder saw project memory AND trailing dynamic ledger
    builder_sys = str(builder_m.seen[0][0].content)
    assert "Project conventions (harness memory)" in builder_sys
    assert builder_m.seen[0][-1].additional_kwargs.get("appbuilder_dynamic") is True
    assert "Habits page" in builder_m.seen[0][-1].content

    # Builder permissions enforced: allowed /app, /acceptance read, /runs/<run>/exec read;
    # denied /hidden, /runs/<run>/private.log, /acceptance write.
    b_tools = [m.content for m in builder_m.seen[1] if isinstance(m, ToolMessage)]
    assert "Template app" in b_tools[0]
    assert "visible check" in b_tools[1]
    assert "tsc clean" in b_tools[2]
    assert "denied" in b_tools[3].lower()
    assert "denied" in b_tools[4].lower()
    assert "denied" in b_tools[5].lower()
    assert "conflict recorded" in b_tools[6]
    assert ledger.entries[i1].conflicts == ["check expects /tasks but ledger says /habits"]

    # Steering reached the active builder subagent on step 2!
    b_step2_humans = [m.content for m in builder_m.seen[1] if isinstance(m, HumanMessage)]
    assert any("add a clear heading to the habits page" in h for h in b_step2_humans)
    assert steering.applied == ["add a clear heading to the habits page"]

    # Builder's edit to /app succeeded!
    assert "Habit Tracker" in (p.app / "src" / "app" / "page.tsx").read_text()


def test_command_approval_interrupt_and_session_mapping(tmp_path: Path):
    """Command approval inside builder bubbles up to Session._handle_interrupts and resumes cleanly."""
    p = Project.create("intr app", root=tmp_path)
    console = Console(record=True)
    sess = Session(p, Settings(ask_before_commands=True), Profile(kind="developer"), console)

    builder_m = ScriptedModel(
        label="builder",
        script=[
            # Unknown command triggers command_approval interrupt inside DockerSandbox.execute
            ai("", call("execute", command="curl https://example.com")),
            ai("found another way"),
        ],
    )
    orch_m = ScriptedModel(
        label="orchestrator",
        script=[
            ai("", call("task", description="fetch data", subagent_type="builder")),
            ai("all set"),
        ],
    )

    answers = iter(["n"])  # decline curl

    async def fake_ask(prompt: str) -> str:
        console.print(f"? {prompt}")
        return next(answers)

    sess.ask = fake_ask  # type: ignore[method-assign]

    async def run():
        sess.agent = await build_orchestrator(
            p, sess.stack, sess.supervisor, sess.ledger, sess.settings, sess.tracer,
            sess.steering, sess.budget, sess.profile, InMemorySaver(),
            orchestrator_model=orch_m, builder_model=builder_m, post_edit_enabled=False,
        )
        await sess.run_turn("Try fetching external data")

    asyncio.run(run())

    # Declined command_approval passed False (not a truthy dict!) -> sandbox returned "Not run: ... declined"
    b_tool_res = [m.content for m in builder_m.seen[-1] if isinstance(m, ToolMessage)]
    assert any("declined" in c.lower() for c in b_tool_res)

    # Subagent namespace mapped to [builder] in scrollback output!
    rendered = console.export_text()
    # The story view: a section per step, the declined command marked, the coordinator's reply as chat.
    assert "Building your app" in rendered and "◆ all set" in rendered and "running `curl" not in rendered  # routine commands: /verbose only
    assert "Command approval" in rendered
    # Turn incremented in both meta and ledger
    assert p.meta["turn"] == 1
    assert sess.ledger.turn == 1


def test_turn_commit_and_undo_command(tmp_path: Path):
    """A completed build turn commits app/ once; /undo reverts it reversibly."""
    p = Project.create("turn undo", root=tmp_path)
    orig = (p.app / "src" / "app" / "page.tsx").read_text()
    console = Console(record=True)
    sess = Session(p, Settings(), Profile(kind="developer"), console)
    i1 = sess.ledger.propose(title="Brand home", statement="Home title says Focus Board", source="stated")
    sess.ledger.set_status(i1, "approved", by="user")

    builder_m = ScriptedModel(
        label="builder",
        script=[
            ai("", call("read_file", file_path="/app/src/app/page.tsx")),
            ai("", call("edit_file", file_path="/app/src/app/page.tsx", old_string="Template app", new_string="Focus Board")),
            ai("Updated home heading to Focus Board."),
        ],
    )
    orch_m = ScriptedModel(
        label="orchestrator",
        script=[
            # Orchestrator should NOT have `execute`; calling it fails cleanly
            ai("", call("task", description="Implement I-01", subagent_type="builder")),
            ai("Done: home page updated."),
        ],
    )

    async def run():
        sess.agent = await build_orchestrator(
            p, sess.stack, sess.supervisor, sess.ledger, sess.settings, sess.tracer,
            sess.steering, sess.budget, sess.profile, InMemorySaver(),
            orchestrator_model=orch_m, builder_model=builder_m, post_edit_enabled=False,
            done_gate_enabled=False,
        )
        await sess.run_turn("Build Focus Board home heading")
        assert "Focus Board" in (p.app / "src" / "app" / "page.tsx").read_text()
        assert p.dirty_files() == []
        sha_after_turn = p.head()
        assert "turn 1:" in p.git("log", "-1", "--pretty=%s")

        # /intent prints the ledger
        await sess.command("/intent")
        # /undo reverts the turn commit
        await sess.command("/undo")
        assert (p.app / "src" / "app" / "page.tsx").read_text() == orig
        assert p.head() != sha_after_turn
        assert p.dirty_files() == []

    asyncio.run(run())
    out = console.export_text()
    assert "saved · /undo takes this turn back" in out
    assert "Brand home" in out
    assert "undone:" in out


def test_session_handle_interrupts_payload_shapes(tmp_path: Path):
    """Every interrupt type produces the exact resume payload its middleware expects."""
    p = Project.create("shape app", root=tmp_path)
    sess = Session(p, Settings(), None, Console(record=True))
    answers = iter(["5", "y", "n", "y", "y"])

    async def fake_ask(_prompt: str) -> str:
        return next(answers)

    sess.ask = fake_ask  # type: ignore[method-assign]
    intrs = [
        SimpleNamespace(id="i1", value={"type": "budget", "spent": 2.1, "cap": 2.0}),
        SimpleNamespace(id="i2", value={"type": "command_approval", "command": "curl x", "reason": "network"}),
        SimpleNamespace(id="i3", value={"type": "loop", "tool": "execute", "message": "looping"}),
        SimpleNamespace(id="i4", value={"type": "edit_churn", "path": "/app/a.ts", "edits": 16, "message": "churn"}),
        SimpleNamespace(id="i5", value={"action_requests": [{"name": "deploy"}]}),
    ]
    cmd = asyncio.run(sess._handle_interrupts(intrs))
    assert cmd.resume == {
        "i1": {"raise_to": 5.0},
        "i2": True,
        "i3": {"allow": False},
        "i4": {"allow": True},
        "i5": {"decisions": [{"type": "approve"}]},
    }
