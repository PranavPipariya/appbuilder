"""The fixes from the first from-scratch build: independent checks, no mid-build approvals,
honest command status, and never-run tests that don't count as attempts."""

from appbuilder.escalate import Escalation
from appbuilder.sandbox import DockerSandbox
from appbuilder.trace import exit_code
from appbuilder.ui_live import _args
from appbuilder.verifier import spec_problem


def test_serial_and_fixed_accounts_are_refused():
    assert spec_problem('test.describe.configure({ mode: "serial" });')
    assert spec_problem("test.describe.serial('x', () => {})")
    assert spec_problem('const OWNER = { email: "alice@test.com", password: "x" };')
    ok = 'const email = `owner-${run}-${Math.random().toString(36).slice(2, 8)}@test.com`;'
    assert spec_problem(ok) is None


def test_exit_code_read_from_either_end():
    assert exit_code("built\n[exit 0]") == 0
    assert exit_code("exit 2 · 3 type error(s)\nsrc/a.ts:1") == 2
    assert exit_code("exit 0 · 900 lines (shaped)\n-- tail --\n[full log: x]") == 0
    assert exit_code("Refused: git writes") == 126
    assert exit_code("no marker") is None


def test_clipped_write_still_names_its_file():
    ev = {"args": {"_clipped": '{"file_path": "/app/src/db/schema.ts", "content": "export const x = \\"long'}}
    assert _args(ev)["file_path"] == "/app/src/db/schema.ts"


def test_sandbox_runs_without_asking_by_default(tmp_path):
    sb = DockerSandbox(tmp_path, "nope", tmp_path)
    ran = []
    sb.run = lambda command, timeout=None: ran.append(command) or "ran"  # type: ignore[method-assign]
    assert sb.execute("node scripts/x.mjs") == "ran" and ran == ["node scripts/x.mjs"]
    assert "Refused" in sb.execute("git commit -am x").output


def test_skipped_checks_are_not_attempts(tmp_path):
    esc = Escalation.__new__(Escalation)
    from collections import defaultdict
    esc.history, esc.fails, esc.attempts, esc.last_ws = defaultdict(list), defaultdict(int), 3, None
    esc.escalated_conflicts = set()
    esc.ledger = type("L", (), {"by_status": lambda self, *a: []})()
    for i in range(4):
        esc._report = lambda i=i: {"workspace_hash": str(i), "checks": [{"id": "AC-16n", "status": "skipped", "ledger_id": "I-16"}]}
        assert esc.observe() is None
    assert esc.fails["AC-16n"] == 0


def test_byok_calls_record_the_upstream_cost():
    from appbuilder.trace import _cost
    assert _cost({"cost": 0.0, "cost_details": {"upstream_inference_cost": 9e-07}}) == 9e-07   # billed by the provider
    assert _cost({"cost": 0.0021, "cost_details": {"upstream_inference_cost": 0.0021}}) == 0.0021
    assert _cost({}) is None


def test_catch_all_routes_are_writable_but_traversal_is_not(tmp_path):
    from deepagents.middleware.filesystem import _resolve_real_path
    sb = DockerSandbox(tmp_path, "nope", tmp_path)
    (tmp_path / "src/app/api/auth/[...all]").mkdir(parents=True)
    for ok in ("/src/app/api/auth/[...all]/route.ts", "/src/app/docs/[[...slug]]/page.tsx"):
        assert _resolve_real_path(sb, ok) == ok                 # F48: these were refused as "traversal"
    import pytest
    for bad in ("/src/../../etc/passwd", "/../outside", "/src/app/../../../x"):
        with pytest.raises(ValueError):
            sb._resolve_path(bad)


def test_migrations_that_a_fresh_database_never_gets_are_caught(tmp_path):
    import json as _j
    from appbuilder.checks import schema_drift, unregistered_migrations
    (tmp_path / "drizzle" / "meta").mkdir(parents=True)
    (tmp_path / "src" / "db").mkdir(parents=True)
    (tmp_path / "drizzle" / "0000_init.sql").write_text("create table note ();")
    (tmp_path / "drizzle" / "0001_habits.sql").write_text("create table habit ();")       # hand-written, unregistered
    (tmp_path / "drizzle" / "meta" / "_journal.json").write_text(_j.dumps({"entries": [{"tag": "0000_init"}]}))
    (tmp_path / "src" / "db" / "schema.ts").write_text('export const habit = pgTable("habit", {});\nexport const note = pgTable(\'note\', {});')
    assert unregistered_migrations(tmp_path) == ["drizzle/0001_habits.sql is not in the migration journal, so a fresh database never runs it"]
    assert schema_drift(tmp_path, {"note"}) == ['table "habit" is in the schema but no migration creates it']
    assert schema_drift(tmp_path, {"note", "habit"}) == []
