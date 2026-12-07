"""Phase 7 without Docker: hidden symptoms, escalation, explorer reproduction filter."""
import asyncio
import json

from appbuilder import explorer as ex_mod
from appbuilder.checks import CheckResult, RunReport, symptom_only
from appbuilder.config import Settings
from appbuilder.escalate import Escalation
from appbuilder.ledger import Ledger
from appbuilder.trace import Tracer
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


def test_hidden_failure_reaches_builder_as_symptom_only():
    raw = CheckResult(id="AC-01a-h1", status="fail", title="a habit whose name contains an apostrophe persists after reload",
                      symptom='Expected: "O\'Brien\'s run" Received: ""', evidence_path="/hidden/runs/r/trace.zip")
    c = symptom_only(raw, {"AC-01a": "I-01"})
    assert c.hidden and c.ledger_id == "I-01" and c.evidence_path is None
    assert c.symptom == "hidden variant of AC-01a failed: a habit whose name contains an apostrophe persists after reload"
    assert "O'Brien" not in c.symptom
    rep = RunReport(run_id="r", git_sha="a" * 40, workspace_hash="w", hashes_ok=True, static_ok=True, boot_ok=True,
                    checks=[CheckResult(id="AC-01a", status="pass")], hidden_checks=[c], hidden_ok=False, regression_ok=True)
    text = rep.format_for_agent()
    assert not rep.overall_ok and "hidden variants 0/1" in text and "O'Brien" not in text and "/hidden/runs" not in text


def _report(project, ws, statuses, hidden=()):
    rep = {"workspace_hash": ws, "checks": [{"id": k, "status": v, "ledger_id": "I-01", "symptom": f"{k} broke"} for k, v in statuses.items()],
           "hidden_checks": list(hidden)}
    (project.harness / "runs").mkdir(exist_ok=True)
    (project.harness / "runs" / "latest_run_report.json").write_text(json.dumps(rep))


def test_escalation_after_three_real_attempts_not_reverifies(tmp_path):
    p = Project.create("esc", root=tmp_path)
    led = Ledger(p.harness / "intent")
    eid = led.propose(title="Streak", statement="resets at local midnight", source="stated", by="intent")
    led.set_status(eid, "approved", by="user")
    esc = Escalation(p, led)
    _report(p, "w1", {"AC-01a": "fail"}); assert esc.observe() is None
    _report(p, "w1", {"AC-01a": "fail"}); assert esc.observe() is None       # same code re-verified: not an attempt
    _report(p, "w2", {"AC-01a": "fail"}); assert esc.observe() is None
    _report(p, "w3", {"AC-01a": "fail"}); payload = esc.observe()
    assert payload["reason"] == "attempts" and payload["ledger_id"] == "I-01" and payload["statement"] == "resets at local midnight"
    note = esc.apply(payload, {"action": "change", "statement": "resets 24h after the last check-in"})
    assert "re-author" in note and led.entries["I-01"].statement == "resets 24h after the last check-in"
    assert esc.fails == {}


def test_escalation_oscillation_and_conflict_and_defer(tmp_path):
    p = Project.create("osc", root=tmp_path)
    led = Ledger(p.harness / "intent")
    eid = led.propose(title="A", statement="x", source="stated", by="intent"); led.set_status(eid, "approved", by="user")
    esc = Escalation(p, led, attempts=9)
    seq = [{"A": "pass", "B": "fail"}, {"A": "fail", "B": "pass"}, {"A": "pass", "B": "fail"}, {"A": "fail", "B": "pass"}]
    payload = None
    for i, st in enumerate(seq):
        _report(p, f"w{i}", st)
        payload = esc.observe() or payload
    assert payload and payload["reason"] == "oscillation" and payload["check"] == "A" and "B" in payload["message"]
    esc.apply(payload, {"action": "defer"})
    assert led.entries["I-01"].status == "deferred"
    e2 = led.propose(title="C", statement="y", source="stated", by="intent"); led.set_status(e2, "approved", by="user")
    led.flag_conflict(e2, "The spec says X; doing that conflicts with Y", by="builder")
    _report(p, "w9", {})
    c = esc.observe()
    assert c["reason"] == "conflict" and c["ledger_id"] == e2 and "conflicts with Y" in c["message"]
    _report(p, "w10", {}); assert esc.observe() is None                       # escalated once per conflict


def test_explorer_keeps_only_findings_that_reproduced(tmp_path, monkeypatch):
    p = Project.create("ex", root=tmp_path)
    led = Ledger(p.harness / "intent")
    calls = {"n": 0}

    def fake_browser(stack, body, timeout=180):
        calls["n"] += 1
        if "items" in body or "getBoundingClientRect" in body:
            return {"status": 200, "items": [["button", "", "save", "", "Save"]], "__console_errors": []}
        if "REPRO" in body:
            return {"__error": "EXPECTATION: title persists", "__console_errors": []}
        if "FLAKY" in body:
            return {"__error": "timeout"} if calls["n"] % 2 else {"ok": True, "__console_errors": []}
        return {"ok": True, "__console_errors": []}

    monkeypatch.setattr(ex_mod, "run_browser", fake_browser)
    findings = {"findings": [
        {"probe_id": "P1", "title": "Saved title disappears after reload", "kind": "bug", "expected": "title kept", "observed": "empty"},
        {"probe_id": "P2", "title": "Flaky thing", "kind": "bug", "expected": "a", "observed": "b"},
        {"probe_id": "P3", "title": "Sorting unclear", "kind": "unclear", "expected": "newest first?", "observed": "oldest first"}],
        "coverage": ["/"]}
    model = ScriptedModel(script=[
        ai("", call("dom_snapshot", route="/", signed_in=True)),
        ai("", call("run_probe", title="persist", body="// REPRO")),
        ai("", call("run_probe", title="flaky", body="// FLAKY")),
        ai("", call("run_probe", title="sort", body="// REPRO sort")),
        ai("", call("ExplorerFindings", **findings)),
    ])
    out = asyncio.run(ex_mod.explore(p, stack=None, ledger=led, settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model))
    assert [f.probe_id for f in out.findings] == ["P1", "P3"]                  # P2 was flaky: dropped by the harness
    assert len(out.regression_specs) == 1 and (p.harness / out.regression_specs[0]).read_text().count("[EX-01]") == 1
    assert out.proposed_ids and led.entries[out.proposed_ids[0]].status == "proposed"
    assert json.loads((p.harness / "acceptance" / "hashes.json").read_text())  # regression spec frozen into the manifest


def test_parallel_probes_get_distinct_ids(tmp_path, monkeypatch):
    import time as _t
    p = Project.create("par", root=tmp_path)
    led = Ledger(p.harness / "intent")
    monkeypatch.setattr(ex_mod, "run_browser", lambda stack, body, timeout=180: (_t.sleep(0.2), {"ok": True, "__console_errors": []})[1])
    model = ScriptedModel(script=[
        ai("", call("run_probe", title="a", body="1"), call("run_probe", title="b", body="2"), call("run_probe", title="c", body="3")),
        ai("", call("ExplorerFindings", findings=[], coverage=[])),
    ])
    out = asyncio.run(ex_mod.explore(p, stack=None, ledger=led, settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model))
    assert sorted(pr["id"] for pr in out.probes) == ["P1", "P2", "P3"]
