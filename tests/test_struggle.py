"""When the builder struggles: stop a loop for good, and switch to a stronger model."""
from types import SimpleNamespace

from appbuilder.config import ModelSettings
from appbuilder.guards import LoopGuard
from appbuilder.models import ModelBoost


def _req(name="read_file", path="/app/src/page.tsx"):
    return SimpleNamespace(tool_call={"name": name, "id": "1", "args": {"file_path": path}})


def test_refused_repeats_end_the_builders_turn_and_report_stuck():
    stuck = []
    g = LoopGuard(workspace_hash=lambda: "same", on_stuck=stuck.append, stuck_after=3)
    g._denied.add((g._fp(_req().tool_call), "same"))       # the user already said stop to this call
    for _ in range(2):
        assert "Blocked" in g._before(_req()).content
        assert g.before_model({}, None) is None             # not yet
    g._before(_req())
    out = g.before_model({}, None)                          # third refusal in a row: end the turn
    assert out["jump_to"] == "end" and out["messages"][0].content.startswith("STUCK:")
    assert stuck and "read_file" in stuck[0]
    assert g.before_model({}, None) is None                 # streak cleared after stopping


def test_exploring_with_a_few_repeats_is_not_stuck():
    """The bug from the live game run: three warned repeats while reading ended the builder after a minute."""
    g = LoopGuard(workspace_hash=lambda: "same", stuck_after=3)
    for path in ("a.ts", "b.ts", "c.ts"):
        for _ in range(2):
            g.history.append((g._fp(_req(path=path).tool_call), "r", "same"))
        assert "Skipped" in g._before(_req(path=path)).content          # third identical call: warned
    assert g.before_model({}, None) is None                             # warnings alone never stop the builder


def test_a_call_that_runs_resets_the_streak():
    g = LoopGuard(workspace_hash=lambda: "same", stuck_after=3)
    g._denied.add((g._fp(_req().tool_call), "same"))
    g._before(_req()); g._before(_req())
    g._after(_req(path="/app/other.ts"), SimpleNamespace(content="ok", status="success"))   # something else ran
    g._before(_req())
    assert g.before_model({}, None) is None


def test_a_code_change_resets_the_streak():
    ws = {"v": "a"}
    g = LoopGuard(workspace_hash=lambda: ws["v"], stuck_after=3)
    g._denied.add((g._fp(_req().tool_call), "a"))
    g._before(_req()); g._before(_req())
    ws["v"] = "b"                                           # the builder changed something
    g._denied.add((g._fp(_req().tool_call), "b"))
    g._before(_req())
    assert g.before_model({}, None) is None


def test_boost_switches_model_only_after_repeated_failures_and_resets_per_turn():
    seen = []
    boost = ModelBoost(ModelSettings(model="deepseek/deepseek-v4-pro"), after_failures=2, on_change=seen.append)
    boost._model = "STRONG"                                  # don't build a real client in a unit test

    class Req:
        def __init__(self, model): self.model = model
        def override(self, **kw): return Req(kw["model"])

    run = lambda: boost.wrap_model_call(Req("cheap"), lambda r: r.model)
    boost.note_verdict(False); assert run() == "cheap"
    boost.note_verdict(True); boost.note_verdict(False); assert run() == "cheap"   # a pass resets the count
    boost.note_verdict(False); assert run() == "STRONG" and seen == ["2 failed verifications in a row"]
    boost.reset(); assert run() == "cheap"
    boost.activate("the builder got stuck: x"); assert run() == "STRONG"
    assert ModelBoost(None).activate("x") is None                # no strong model configured: stays cheap


def test_verification_refuses_to_run_on_the_bare_template(tmp_path):
    from appbuilder.verifier import nothing_built
    from appbuilder.workspace import Project
    p = Project.create("fresh", root=tmp_path)
    assert nothing_built(p)                                   # turn 0, template untouched
    (p.app / "src" / "app" / "page.tsx").write_text("export default function P() { return <h1>Rooms</h1> }\n")
    assert not nothing_built(p)                               # the builder changed something


def test_harness_sends_the_first_delegation_to_the_builder(tmp_path):
    from appbuilder.orchestrator import BuildFirst
    from appbuilder.workspace import Project
    p = Project.create("order", root=tmp_path)
    bf = BuildFirst(p)
    call = lambda sub: {"name": "task", "id": "1", "args": {"subagent_type": sub, "description": "x"}}
    assert "Refused" in bf._refuse(call("verifier")).content                 # nothing built: verifier refused
    assert "Refused" in bf._refuse(call("verifier_author")).content
    assert bf._refuse(call("builder")) is None
    (p.app / "src" / "app" / "page.tsx").write_text("export default function P() { return null }\n")
    assert bf._refuse(call("verifier")) is None                              # once something exists, verify freely


def test_verifier_without_a_model_records_the_reports_verdict(tmp_path):
    import asyncio
    from appbuilder.checks import CheckResult, RunReport, VerificationRunner
    from appbuilder.ledger import Ledger
    from appbuilder.trace import Tracer
    from appbuilder.verifier import VerdictRecorder, harness_verifier, load_latest_verdict
    from appbuilder.workspace import Project
    p = Project.create("v", root=tmp_path)
    (p.app / "src" / "app" / "page.tsx").write_text("export default function P() { return null }\n")
    led, tr, seen = Ledger(p.harness / "intent"), Tracer(harness_dir=p.harness), []

    class Runner(VerificationRunner):
        def __init__(self): pass
        def run(self, run_id):
            return RunReport(run_id=run_id, git_sha=p.head(), workspace_hash="w", hashes_ok=True, static_ok=True, boot_ok=True,
                             regression_ok=False, checks=[CheckResult(id="UT-01", status="fail", symptom="EXPECTATION: x")])

    rec = VerdictRecorder(p, led, tr, reset_repair=lambda: None, on_verdict=seen.append)
    out = asyncio.run(harness_verifier(p, Runner(), rec, tr).ainvoke({"messages": [{"role": "user", "content": "verify"}]}))
    v = load_latest_verdict(p.harness)
    assert v.overall == "fail" and v.checks[0].id == "UT-01" and seen and seen[0].overall == "fail"
    assert "UT-01" in out["messages"][-1].content                     # the orchestrator gets the shaped report


def test_writes_return_immediately_and_typecheck_arrives_with_the_next_action():
    import asyncio, time
    from langchain_core.messages import ToolMessage
    from appbuilder.guards import PostEditCheck

    class Sandbox:
        runs = 0
        def run(self, cmd, timeout=None):
            Sandbox.runs += 1
            time.sleep(0.3)                                       # a slow tsc
            return SimpleNamespace(output="exit 2 · 1 type error(s)\nsrc/app/page.tsx:3:1 TS2322 bad\n[full log: x]")

    pe = PostEditCheck(Sandbox())

    async def go():
        write = SimpleNamespace(tool_call={"name": "write_file", "id": "1", "args": {"file_path": "/app/src/app/page.tsx"}})
        ok = lambda req: ToolMessage(content="Updated file", tool_call_id="1", name="write_file")
        t0 = time.perf_counter()
        r1 = await pe.awrap_tool_call(write, lambda req: asyncio.sleep(0, result=ok(req)))
        assert time.perf_counter() - t0 < 0.1 and "typecheck" not in r1.content      # no blocking
        await asyncio.sleep(0.5)
        read = SimpleNamespace(tool_call={"name": "read_file", "id": "2", "args": {}})
        r2 = await pe.awrap_tool_call(read, lambda req: asyncio.sleep(0, result=ToolMessage(content="file", tool_call_id="2", name="read_file")))
        assert "background typecheck" in r2.content and "page.tsx:3:1" in r2.content
    asyncio.run(go())
    assert Sandbox.runs == 1
