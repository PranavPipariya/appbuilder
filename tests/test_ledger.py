import json

import pytest

from appbuilder.ledger import Ledger, LedgerError, ledger_tools


def make(tmp_path):
    led = Ledger(tmp_path / "intent")
    led.start_turn(1)
    a = led.propose(title="Users sign up", statement="Given a visitor, when they sign up with email and password, then they land on /habits",
                    source="stated", category="auth", reversibility="irreversible", by="intent")
    b = led.propose(title="Private habits", statement="Given user A's habit, when user B lists habits, then A's habit is absent",
                    source="default", category="privacy", reversibility="irreversible", by="intent")
    c = led.propose(title="Dark mode", statement="A toggle switches themes", source="expanded", category="design", by="intent")
    return led, a, b, c


def test_event_sourced_and_replayable(tmp_path):
    led, a, b, c = make(tmp_path)
    led.set_status(a, "approved", by="user")
    led.set_status(c, "rejected", by="user")
    again = Ledger(tmp_path / "intent")
    assert again.version == led.version == 6
    assert again.entries[a].status == "approved" and again.entries[c].status == "rejected"
    assert [h.change for h in again.entries[a].history] == ["proposed (stated)", "approved"]


def test_out_of_band_edit_is_detected(tmp_path):
    led, a, *_ = make(tmp_path)
    snap = json.loads(led.snapshot_path.read_text())
    snap["entries"][0]["status"] = "approved"  # someone edits the file directly
    led.snapshot_path.write_text(json.dumps(snap))
    with pytest.raises(LedgerError, match="edited outside the harness"):
        Ledger(tmp_path / "intent")


def test_agents_cannot_approve_or_finish_or_edit_approved(tmp_path):
    led, a, b, c = make(tmp_path)
    for status in ("approved", "rejected", "done"):
        with pytest.raises(LedgerError):
            led.set_status(a, status, by="builder")
    with pytest.raises(LedgerError):
        led.set_status(a, "done", by="user")  # only the gate marks done
    led.set_status(a, "approved", by="user")
    with pytest.raises(LedgerError, match="can't change it"):
        led.amend(a, reason="simplify", statement="anything", by="builder")
    led.set_status(b, "deferred", by="builder", reason="needs a key")  # agents may defer with a reason
    with pytest.raises(LedgerError):
        led.set_status(c, "deferred", by="builder")  # ...but not without one


def test_gaps_and_render(tmp_path):
    led, a, b, c = make(tmp_path)
    led.set_status(a, "approved", by="user")
    led.set_status(b, "approved", by="user")
    led.link_check(a, "AC-01a")
    led.link_check(b, "AC-02n", negative=True)
    led.set_status(c, "rejected", by="user")
    assert led.gaps() == []
    text = led.render()
    assert "APPROVED" in text and "AC-02n" in text and "Dark mode" not in text
    assert "Dark mode" in led.render(include_rejected=True)


def test_tools_respect_role(tmp_path):
    led, a, *_ = make(tmp_path)
    names = {t.name for t in ledger_tools(led, "builder", allow=("view", "conflict", "defer"))}
    assert names == {"ledger_view", "ledger_flag_conflict", "ledger_defer"}
    propose = next(t for t in ledger_tools(led, "intent", allow=("propose",)))
    out = propose.invoke({"title": "Weekly email", "statement": "Every Monday...", "source": "expanded"})
    assert out == "proposed I-04" and led.entries["I-04"].status == "proposed"


def test_core_ids_includes_picked_extras_reference_features_and_one_privacy(tmp_path):
    from appbuilder.ledger import core_ids
    led = Ledger(tmp_path / "intent")
    e_stated = led.propose(title="Add items", statement="User adds items", source="stated", category="feature", by="intent")
    e_extra = led.propose(title="Item tags", statement="Tag items", source="expanded", category="feature", by="intent")
    e_ref = led.propose(title="Trello: Kanban columns", statement="Columns", source="inferred", category="feature", by="intent")
    e_irrev = led.propose(title="Multi-tenant orgs", statement="Orgs", source="default", category="auth", reversibility="irreversible", by="intent")
    e_detail = led.propose(title="Empty state", statement="Show message", source="default", category="behavior", by="intent")
    e_design = led.propose(title="Design: Fresh", statement="Green", source="stated", category="design", by="intent")
    e_priv1 = led.propose(title="Only I see my data", statement="Private", source="stated", category="privacy", by="intent")
    e_priv2 = led.propose(title="Default privacy", statement="Only own data", source="default", category="privacy", by="intent")
    for eid in (e_stated, e_extra, e_ref, e_irrev, e_detail, e_design, e_priv1, e_priv2):
        led.set_status(eid, "approved", by="user")
    got = core_ids(led)
    assert got == [e_stated, e_extra, e_ref, e_irrev, e_priv1]
    assert e_detail not in got and e_design not in got and e_priv2 not in got
