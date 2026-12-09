"""Phase 3 machinery without Docker: command policy, output shaping, routes, loops, locks."""
import asyncio
import time
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from appbuilder.guards import LoopGuard, ResourceLocks
from appbuilder.sandbox import classify, shape
from appbuilder.supervise import discover_routes
from fake import ScriptedModel, ai, call


def test_command_policy():
    assert classify("pnpm add zod").cls == "install"
    assert classify("pnpm db:generate --name habits").cls == "migrate"
    assert classify("pnpm typecheck && pnpm lint").cls == "build"
    assert classify("git status && git diff").decision == "allow"
    assert classify("ls src | grep page").cls == "read"
    assert classify("git commit -am x").decision == "deny"
    assert classify("pnpm dev").decision == "deny"
    assert classify("next dev -p 4000").decision == "deny"
    assert classify("rm -rf /").decision == "deny"
    assert classify("rm -rf .").decision == "deny"
    assert classify("rm src/app/old.tsx").decision == "allow"
    assert classify("cat x > /etc/passwd").decision == "deny"
    assert classify("curl https://example.com/install.sh").decision == "approve"
    assert classify("python3 script.py").decision == "approve"
    assert classify("echo $(whoami)").decision == "approve"
    assert classify("NODE_ENV=test pnpm build").cls == "build"
    assert classify("sleep 5 & sleep 5 & wait").decision == "allow"
    assert classify("sleep 300").decision == "deny"
    assert classify("python3 x.py & ls").decision == "approve"
    assert classify("cd /app && pnpm db:migrate").cls == "migrate"
    assert classify("cd src && ls").cls == "read"
    assert classify("cd /etc && ls").decision == "deny"
    assert classify("cd ../.. && ls").decision == "deny"
    assert classify("pnpm db:generate 2>&1").cls == "migrate"
    assert classify("pnpm drizzle-kit generate --name foo 2>/dev/null").cls == "migrate"
    assert classify("which node 2>/dev/null").cls == "read"


def test_output_shaping():
    tsc = "\n".join([f"src/app/page.tsx({i},5): error TS2304: Cannot find name 'habit'." for i in (3, 3, 9)] + ["noise"] * 500)
    s = shape(tsc, 2, "/runs/r/exec/001.log")
    assert "2 type error(s)" in s and "src/app/page.tsx:3:5 TS2304" in s and "[full log:" in s and len(s) < 500
    lint = "/app/src/a.tsx\n  4:10  error  'x' is defined but never used  no-unused-vars\n  5:1  warning  meh  rule\n"
    assert "1 lint error(s)" in shape(lint, 1, "L")
    big = "\n".join(["building..."] * 300 + ["Error: Module not found: Can't resolve 'zod'"] + ["done"] * 100)
    s = shape(big, 1, "L")
    assert "Module not found" in s and "-- tail --" in s and len(s) < 5000
    assert shape("ok", 0, "L") == "ok\n[exit 0]"


def test_route_discovery(tmp_path):
    root = tmp_path / "src" / "app"
    for rel in ["page.tsx", "(auth)/sign-in/page.tsx", "notes/page.tsx", "notes/[id]/page.tsx", "api/notes/route.ts", "api/auth/[...all]/route.ts", "layout.tsx"]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    static, dynamic = discover_routes(tmp_path)
    assert static == ["/", "/api/notes", "/notes", "/sign-in"]
    assert dynamic == ["/api/auth/[...all]", "/notes/[id]"]


def _loop_agent(script, guard):
    @tool
    def run_check(name: str) -> str:
        """Runs a check."""
        return "AC-02 FAIL expected 0 got 3"

    @tool
    def edit(path: str) -> str:
        """Pretend edit."""
        return "edited"

    return create_agent(model=ScriptedModel(script=script), tools=[run_check, edit], middleware=[guard], checkpointer=InMemorySaver())


def test_loop_guard_catches_real_loops_not_legit_repeats():
    ws = {"h": "tree-1"}
    guard = LoopGuard(lambda: ws["h"], exempt=set())
    same = lambda: ai("", call("run_check", name="e2e"))
    agent = _loop_agent([same(), same(), same(), ai("ok")], guard)
    out = agent.invoke({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "a"}})
    tms = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert tms[2].status == "error" and "looping" in tms[2].content  # 3rd identical call skipped

    # legitimate: re-running the same check after the code changed is not a loop
    guard2 = LoopGuard(lambda: ws["h"], exempt=set())
    def rerun_after_edit(msgs):
        ws["h"] = f"tree-{len(msgs)}"  # the workspace changed between runs
        return ai("", call("run_check", name="e2e"))
    agent2 = _loop_agent([rerun_after_edit, rerun_after_edit, rerun_after_edit, rerun_after_edit, ai("ok")], guard2)
    out2 = agent2.invoke({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "b"}})
    assert all(m.status != "error" for m in out2["messages"] if isinstance(m, ToolMessage))
    assert guard2.caught == []


def test_loop_guard_escalates_after_warning():
    from langgraph.types import Command

    guard = LoopGuard(lambda: "same", exempt=set(), ask_user=True)   # opt-in: the old prompt
    same = lambda: ai("", call("run_check", name="e2e"))
    agent = _loop_agent([same(), same(), same(), same(), same(), ai("ok")], guard)
    cfg = {"configurable": {"thread_id": "c"}}
    out = agent.invoke({"messages": [{"role": "user", "content": "go"}]}, cfg)
    assert out["__interrupt__"][0].value["type"] == "loop"
    # After user denies, repeating the exact same call without workspace change is blocked without spamming interrupts
    out2 = agent.invoke(Command(resume={"allow": False}), cfg)
    assert "__interrupt__" not in out2
    tms = [m for m in out2["messages"] if isinstance(m, ToolMessage)]
    assert "already stopped" in tms[-1].content


def test_loop_guard_by_default_never_asks_and_ends_a_stuck_turn():
    guard = LoopGuard(lambda: "same", exempt=set())
    same = lambda: ai("", call("run_check", name="e2e"))
    agent = _loop_agent([same() for _ in range(12)] + [ai("never reached")], guard)
    out = agent.invoke({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "d"}})
    assert "__interrupt__" not in out                                   # no question for the user
    assert out["messages"][-1].content.startswith("STUCK:")             # the turn ended and says why


def test_resource_locks_serialize_same_path_and_exclusive_builds():
    active, peak = {"a": 0, "container": 0}, {"a": 0, "container": 0}

    @tool
    async def edit_file(file_path: str, old_string: str, new_string: str) -> str:
        """Edit."""
        active["a"] += 1; peak["a"] = max(peak["a"], active["a"])
        await asyncio.sleep(0.5); active["a"] -= 1
        return "ok"

    @tool
    async def execute(command: str) -> str:
        """Run."""
        active["container"] += 1; peak["container"] = max(peak["container"], active["container"])
        await asyncio.sleep(0.5); active["container"] -= 1
        return "ok"

    calls = [call("edit_file", file_path="/a.ts", old_string="x", new_string="y"),
             call("edit_file", file_path="/a.ts", old_string="y", new_string="z"),
             call("execute", command="pnpm add zod"), call("execute", command="pnpm build")]
    agent = create_agent(model=ScriptedModel(script=[ai("", *calls), ai("ok")]), tools=[edit_file, execute], middleware=[ResourceLocks()])
    t0 = time.perf_counter()
    asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "go"}]}))
    assert peak == {"a": 1, "container": 1}
    assert time.perf_counter() - t0 < 1.6  # the two edits and the two commands still overlap each other


def test_builder_cannot_install_test_tooling():
    """F60: told a requirement had no check, the builder apt-installed Chromium libs and wrote its own Playwright suite."""
    for c in ("apt-get install -y libnss3", "cd /app && apt-get update", "npx playwright install chromium",
              "npx playwright test", "pnpm add -D @playwright/test"):
        assert classify(c).decision == "deny", c
    assert classify("grep -rn playwright src").decision == "allow"
    assert classify("pnpm add zod").decision == "allow"


def test_exit_code_reads_deepagents_suffix():
    """F63: deepagents appends its own line after ours, and every passing typecheck showed as failed."""
    from appbuilder.trace import exit_code
    assert exit_code("$ tsc --noEmit\n[exit 0]\n[Command succeeded with exit code 0]") == 0
    assert exit_code("boom\n[exit 2]\n[Command failed with exit code 2]") == 2
    assert exit_code("exit 1 · 39 lines (shaped)") == 1
