"""Phase 6: edit scope, decision report, revert, corrections. Scripted models, real git, no Docker."""
import asyncio
import json
from types import SimpleNamespace

from appbuilder.config import Settings
from appbuilder.ledger import Ledger
from appbuilder.review import latest_report, revert_change, review_turn
from appbuilder.scope import Scope, ScopeGuard, resolve_edit
from appbuilder.trace import Tracer
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


def _req(name, path):
    return SimpleNamespace(tool_call={"name": name, "id": "c1", "args": {"file_path": path}})


def test_scope_guard_blocks_outside_and_expansion_unblocks():
    g = ScopeGuard()
    g.declare(Scope(echo="Primary button → blue", ledger_ids=["I-03"], allowed=["src/components/Button.tsx"]))
    ok = g._check(_req("edit_file", "/app/src/components/Button.tsx"))
    blocked = g._check(_req("write_file", "/app/src/app/layout.tsx"))
    assert ok is None and blocked is not None and blocked.status == "error" and "request_scope_expansion" in blocked.content
    assert g._check(_req("read_file", "/app/src/app/layout.tsx")) is None          # reads are never scoped
    assert g._check(_req("edit_file", "/app/package.json")) is None                 # always allowed
    g.tool().invoke({"reason": "theme token lives in the layout", "paths": ["src/app/layout.tsx"]})
    assert g._check(_req("write_file", "/app/src/app/layout.tsx")) is None
    assert g.scope.expansions[0]["paths"] == ["src/app/layout.tsx"] and g.scope.blocked == ["/app/src/app/layout.tsx"]
    g.declare(None)
    assert g._check(_req("write_file", "/app/anything.ts")) is None                 # no scope declared: plan builds


def test_resolve_edit_parses_plan(tmp_path):
    p = Project.create("edit", root=tmp_path)
    led = Ledger(p.harness / "intent")
    plan = {"kind": "edit", "echo": "Primary buttons → blue; header unchanged", "ledger_ids": ["I-01"],
            "allowed_paths": ["src/app/page.tsx"], "ambiguous": False, "interpretations": []}
    m = ScriptedModel(script=[ai("", call("EditPlan", **plan))])
    out = asyncio.run(resolve_edit("make it blue", p, led, settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=m))
    assert out.echo.startswith("Primary buttons") and out.allowed_paths == ["src/app/page.tsx"]
    sent = json.loads(m.seen[0][-1].content)
    assert sent["request"] == "make it blue" and "/" in sent["routes"] and "ledger" in sent


def test_review_turn_records_inferred_and_revert_restores(tmp_path):
    p = Project.create("rev", root=tmp_path)
    led = Ledger(p.harness / "intent")
    base = p.head()
    page = p.app / "src/app/page.tsx"
    original = page.read_text()
    page.write_text(original.replace("Template app", "Habit app"))
    (p.app / "src/lib/analytics.ts").write_text("export const track = () => {};\n")
    p.commit_turn("turn 1")
    report = {"unrequested": [{"summary": "Added an analytics helper", "files": ["src/lib/analytics.ts"], "reasonable": False, "category": "feature"},
                              {"summary": "Renamed home title", "files": ["src/app/page.tsx"], "reasonable": True, "category": "design"}],
              "stubs": [{"what": "analytics does nothing", "where": "src/lib/analytics.ts"}],
              "decisions": [{"decision": "title copy", "chosen": "Habit app", "alternatives": ["Habits"], "why": "short"}]}
    m = ScriptedModel(script=[ai("", call("DecisionReport", **report))])
    out = asyncio.run(review_turn(p, led, request="build the habit list", base=base, turn=1, settings=Settings(),
                                  tracer=Tracer(harness_dir=p.harness), model=m))
    assert out.inferred_ids == ["I-01"] and led.entries["I-01"].source == "inferred" and led.entries["I-01"].status == "proposed"
    sent = json.loads(m.seen[0][-1].content)
    assert set(sent) == {"request", "ledger", "scope_expansions", "diff"}       # never the builder's own summary
    assert "analytics.ts" in sent["diff"]
    data = latest_report(p)
    assert data["turn"] == 1 and len(data["unrequested"]) == 2
    msg = revert_change(p, data, 1)                                    # the new file is removed
    assert "removed 1" in msg and not (p.app / "src/lib/analytics.ts").exists()
    msg = revert_change(p, data, 2)                                    # the edited file is restored
    assert "Reverted 1" in msg and page.read_text() == original
    assert p.dirty_files() == []


def test_correction_reopens_entry_and_detaches_checks(tmp_path):
    led = Ledger(tmp_path / "intent")
    eid = led.propose(title="Streak reset", statement="resets at UTC midnight", source="stated", by="intent")
    led.set_status(eid, "approved", by="user")
    led.link_check(eid, "AC-01a")
    led.set_status(eid, "done", by="gate")
    old = led.correct(eid, "Given a 3-day streak, when a local day passes with no check-in, then it shows 0", reason="reset at local midnight")
    e = led.entries[eid]
    assert old == ["AC-01a"] and e.status == "approved" and e.checks == [] and "local" in e.statement
    assert e.history[-2].change.startswith("reopened") or any("user corrected" in h.change for h in e.history)
    assert led.gaps() == [e]                                           # shows as a verification gap → checks re-authored
