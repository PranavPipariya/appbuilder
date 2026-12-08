"""Phase 9 kit detection and activation (no Docker)."""
from appbuilder.kits import compose_env, detect, enable
from appbuilder.ledger import Ledger
from appbuilder.workspace import Project


def _led(tmp_path, statements):
    led = Ledger(tmp_path / "intent")
    for t, s in statements:
        e = led.propose(title=t, statement=s, source="stated", by="intent")
        led.set_status(e, "approved", by="user")
    return led


def test_detects_only_what_the_ledger_names(tmp_path):
    led = _led(tmp_path, [
        ("Sign up", "Given a visitor, when they sign up with email and password, then they land on /habits"),
        ("Streak", "Given a 3-day streak, when a local day passes with no check-in, then it resets to 0"),
        ("Private", "Users only see their own data"),
        ("Tick off daily", "I tick my habits off each day and see which days were done every day"),   # F52: not a job
    ])
    assert detect(led) == set()
    led2 = _led(tmp_path / "b", [
        ("Recipe photos", "Users can upload a photo for each recipe"),
        ("Invite", "The owner sends an invite email with a join link"),
        ("Weekly digest", "Every Monday each member gets a digest"),
        ("Live board", "Changes appear for teammates in real-time without refreshing"),
        ("Premium", "Users can upgrade via Stripe checkout"),
    ])
    assert detect(led2) == {"uploads", "email", "jobs", "realtime", "payments"}


def test_enable_records_kits_memory_and_profiles(tmp_path):
    p = Project.create("kits", root=tmp_path)
    led = _led(p.harness, [("Avatars", "Users upload an avatar"), ("Reminders", "A daily reminder is sent at 8am")])
    new = enable(p, led)
    assert new == ["jobs", "uploads"] and p.meta["kits"] == ["jobs", "uploads"]
    mem = (p.harness / "memory" / "AGENTS.md").read_text()
    assert "## Kit: uploads" in mem and "## Kit: background jobs" in mem
    env = compose_env(p)
    assert env["COMPOSE_PROFILES"] == "uploads" and env["WORKFLOW_TARGET_WORLD"] == "@workflow/world-postgres" and env["S3_PORT"]
    assert enable(p, led) == []                                     # idempotent: nothing new, memory not duplicated
    assert (p.harness / "memory" / "AGENTS.md").read_text().count("## Kit: uploads") == 1
