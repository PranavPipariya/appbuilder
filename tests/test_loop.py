"""The build-as-you-go loop with stand-ins for every model and Docker step: seconds, no cost (F95, tier 1)."""
import asyncio

from appbuilder.loop import CheckRun, Final, Slice, make_slices, run_loop, shared_symptom


class Fake:
    """Scripted deps: each async step pops its next answer; everything that happened is recorded."""

    def __init__(self, checks=(), reruns=(), finals=(), retire=(), refuse_after=None):
        self.checks, self.reruns, self.finals = list(checks), list(reruns), list(finals)
        self.retire, self.refuse_after = set(retire), refuse_after
        self.builds, self.said, self.rechecked, self.calls = [], [], [], 0

    async def build(self, brief, thread):
        self.builds.append(brief)
        self.calls += 1

    def refused(self):
        return self.refuse_after is not None and self.calls >= self.refuse_after

    async def check_slice(self, ids):
        return self.checks.pop(0) if self.checks else CheckRun(passed=[f"UT-{i}" for i in ids])

    async def rerun(self, check_ids):
        return self.reruns.pop(0) if self.reruns else CheckRun(passed=list(check_ids))

    async def final(self):
        return self.finals.pop(0) if self.finals else Final(ok=True, layers_ok=True)

    async def recheck(self, failed):
        self.rechecked.append([f[0] for f in failed])
        return [f[0] for f in failed if f[0] in self.retire]

    def say(self, msg):
        self.said.append(msg)

    def titles(self, ids):
        return ", ".join(ids)


SLICES = [Slice("Sign up", ["I-01"]), Slice("Add and list", ["I-02", "I-03"])]
run = lambda deps, **k: asyncio.run(run_loop(deps, SLICES, thread="t", **k))


def test_clean_build_is_one_build_per_slice_and_one_final():
    d = Fake()
    out = run(d)
    assert out.ok and len(d.builds) == 2 and out.slices == [("Sign up", "ok"), ("Add and list", "ok")]
    assert "set up what the whole plan needs" in d.builds[0] and "Slice 2 of 2" in d.builds[1]


def test_a_failing_slice_is_fixed_right_away_in_the_same_memory():
    d = Fake(checks=[CheckRun(), CheckRun(failed=[("UT-2", "I-02", "no row after reload")])])
    out = run(d)
    assert out.ok and len(d.builds) == 3 and "no row after reload" in d.builds[2]
    assert out.slices[1] == ("Add and list", "ok")


def test_a_slice_that_stays_broken_gets_two_tries_then_the_loop_moves_on():
    bad = CheckRun(failed=[("UT-2", "I-02", "no row")])
    d = Fake(checks=[CheckRun(), bad], reruns=[bad, bad], finals=[Final(ok=False, layers_ok=True, failed=bad.failed)] * 2)
    out = run(d)
    assert out.slices[1] == ("Add and list", "failing") and not out.ok
    assert len(d.builds) == 2 + 2 + 1          # two slices, two slice fixes, one final fix: never more


def test_same_symptom_failures_go_to_review_before_any_builder_round():
    same = CheckRun(failed=[("UT-2", "I-02", "waitForURL timeout at /sign-up"), ("UT-3", "I-03", "waitForURL timeout at /sign-up")])
    d = Fake(checks=[CheckRun(), same], retire={"UT-2", "UT-3"})
    out = run(d)
    assert d.rechecked == [["UT-2", "UT-3"]] and len(d.builds) == 2 and out.ok


def test_no_credit_stops_at_once():
    d = Fake(refuse_after=1)
    out = run(d)
    assert out.stopped == "provider" and len(d.builds) == 1 and out.final is None


def test_final_failure_gets_one_fix_then_reports():
    bad = Final(ok=False, layers_ok=True, failed=[("UT-9", "I-04", "total shows 0")])
    d = Fake(finals=[bad, Final(ok=True, layers_ok=True)])
    out = run(d)
    assert out.ok and "total shows 0" in d.builds[-1] and len(d.builds) == 3


def test_broken_production_build_is_fixed_once_from_the_report():
    d = Fake(finals=[Final(ok=False, layers_ok=False, report="next build: Type error in page.tsx"), Final(ok=True, layers_ok=True)])
    out = run(d)
    assert out.ok and "Type error in page.tsx" in d.builds[-1]


def test_broken_production_build_and_failing_check_both_reach_the_builder():
    bad = Final(ok=False, layers_ok=False, failed=[("UT-1", "I-01", "timeout")], report="next build: uncached data outside Suspense")
    d = Fake(finals=[bad, Final(ok=True, layers_ok=True)])
    out = run(d)
    assert out.ok
    assert "uncached data outside Suspense" in d.builds[-1] and "timeout" in d.builds[-1] and "pnpm build" in d.builds[-1]


def test_edit_turn_builds_once_then_final():
    d = Fake()
    out = asyncio.run(run_loop(d, [], thread="t", edit_brief="make the button blue"))
    assert out.ok and d.builds == ["make the button blue"]


def test_shared_symptom():
    assert shared_symptom([("a", "x", "timeout 15000ms at /sign-up 3fa9c1d2"), ("b", "y", "timeout 15000ms at /sign-up 77aa00bb")])
    assert not shared_symptom([("a", "x", "total is 0"), ("b", "y", "row missing")])


def test_slices_from_a_model_and_without_one():
    core = [("I-01", "Sign up and sign in", "s"), ("I-02", "Add an expense", "s"), ("I-03", "List", "s"),
            ("I-04", "Monthly total", "s"), ("I-08", "Private data", "s")]

    async def model(prompt):
        return [{"name": "Sign up", "ids": ["I-01"]}, {"name": "Expenses", "ids": ["I-02", "I-03", "I-99"]}]
    got = asyncio.run(make_slices(core, model))
    assert [s.ids for s in got] == [["I-01"], ["I-02", "I-03"], ["I-04", "I-08"]]   # unknown ids dropped, rest kept
    plain = asyncio.run(make_slices(core, None))
    assert plain[0].ids == ["I-01"] and plain[-1].ids == ["I-08"] and sum(len(s.ids) for s in plain) == 5


def test_keep_going_tests_without_rebuilding():
    """F104: 'keep going' on a built app re-ran the final check and tested nothing new."""
    d = Fake(checks=[CheckRun(passed=["UT-5"]), CheckRun(failed=[("UT-6", "I-06", "edit does not save")])])
    out = asyncio.run(run_loop(d, SLICES, thread="t", check_only=True))
    assert d.builds == [d.builds[0]] and "edit does not save" in d.builds[0]   # only the fix, no slice builds
    assert any("Testing 1 of 2" in m for m in d.said)


def test_slice_brief_skips_prod_build_and_small_apps_collapse_to_one_slice():
    from appbuilder.loop import slice_brief
    b1 = slice_brief(0, 2, SLICES[0], "I-01", first=True)
    b2 = slice_brief(1, 2, SLICES[1], "I-02", first=False)
    assert "Do NOT run `pnpm build`" in b1 and "Do NOT run `pnpm build`" in b2
    assert "without rebuilding" in b2

    called = False
    async def boom(prompt):
        nonlocal called
        called = True
        return []
    got = asyncio.run(make_slices([("I-01", "Add item", "s"), ("I-02", "Delete item", "s")], boom))
    assert not called and len(got) == 1 and got[0].ids == ["I-01", "I-02"]


def test_keep_going_regex_matches_continuation_not_edits():
    from appbuilder.ui import KEEP_GOING_RE
    for ok in ("keep going", "Keep going!", "continue", "fix them", "test the rest"):
        assert KEEP_GOING_RE.fullmatch(ok), ok
    for no in ("add tags to items", "make the header blue", "keep going and add dark mode"):
        assert not KEEP_GOING_RE.fullmatch(no), no


def test_hybrid_orchestrator_delegates_to_app_pipeline_subagent(tmp_path):
    """Hybrid mode: create_deep_agent orchestrator delegates builds/edits to deterministic app_pipeline."""
    from langchain_core.messages import HumanMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from appbuilder.config import Profile, Settings
    from appbuilder.ledger import Ledger
    from appbuilder.orchestrator import SteeringQueue, build_orchestrator
    from appbuilder.stack import Stack
    from appbuilder.supervise import Supervisor
    from appbuilder.trace import BudgetGuard, Tracer
    from appbuilder.workspace import Project
    from fake import ScriptedModel, ai, call

    p = Project.create("hybrid", root=tmp_path)
    ledger = Ledger(p.harness / "intent")
    tracer = Tracer(p.harness)
    tracer.new_run()
    settings = Settings()
    stack = Stack(p)
    sup = Supervisor(stack, tracer)
    called: list[str] = []

    async def fake_pipeline(desc: str) -> str:
        called.append(desc)
        return "Build finished: all checks pass; slices [('Core', 'ok')]."

    orch_m = ScriptedModel(
        label="orchestrator",
        script=[
            ai("", call("task", subagent_type="general-purpose", description="sneak"),
               call("task", subagent_type="app_pipeline", description="Build the approved plan")),
            ai("Done: all checks pass."),
        ],
    )
    dummy = ScriptedModel(label="unused", script=[ai("unused")])

    async def go():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, SteeringQueue(), BudgetGuard(tracer, lambda: 8.0),
            Profile(kind="product"), InMemorySaver(),
            orchestrator_model=orch_m, builder_model=dummy, verifier_model=dummy,
            post_edit_enabled=False, pipeline_fn=fake_pipeline,
        )
        return await agent.ainvoke({"messages": [HumanMessage(content="Build the approved plan")]},
                                   {"configurable": {"thread_id": "t1"}})

    asyncio.run(go())
    assert called == ["Build the approved plan"]
    tool_replies = [m.content for m in orch_m.seen[-1] if isinstance(m, ToolMessage)]
    assert any("Refused: `general-purpose`" in r for r in tool_replies)
    assert any("all checks pass" in r for r in tool_replies)
