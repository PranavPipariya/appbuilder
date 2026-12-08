"""Phase 4 unit tests (zero Docker, zero $): hashing & tamper detection, stub/template scanner,
Playwright report parser, verifier permissions (§4.3), Verdict validation + repair retry (A#22),
7-condition DoneGate (A#3, §6.4), results table rendering, and /checks command.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from rich.console import Console

from appbuilder.checks import (
    CheckResult,
    HashMismatchError,
    LayerResult,
    RunReport,
    assert_hashes_valid,
    check_ledger_coverage,
    extract_check_ids_from_spec,
    parse_playwright_report,
    record_hashes,
    scan_stubs,
    verify_hashes,
)
from appbuilder.config import Profile, Settings, write_json
from appbuilder.guards import git_workspace_hash
from appbuilder.ledger import Ledger
from appbuilder.orchestrator import SteeringQueue, build_orchestrator
from appbuilder.stack import Stack
from appbuilder.supervise import Supervisor
from appbuilder.trace import BudgetGuard, Tracer
from appbuilder.ui import LATER, Session
from appbuilder.verifier import (
    Verdict,
    evaluate_gate,
    latest_run_report_path,
    latest_verdict_path,
    load_latest_verdict,
    promote_verified_ledger_entries,
    render_results_table,
    save_verdict,
    update_verdict_commit_sha,
    validate_verdict,
)
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


# ------------------------------------------------------------------ helpers

def _make_approved_project(tmp_path: Path) -> tuple[Project, Ledger, str]:
    p = Project.create("p4-unit", root=tmp_path)
    ledger = Ledger(p.harness / "intent")
    i1 = ledger.propose(
        title="Bookmarks CRUD",
        statement="Signed-in users can create and list bookmarks at /bookmarks and /api/bookmarks.",
        source="stated",
        category="feature",
        reversibility="irreversible",
    )
    ledger.set_status(i1, "approved", by="user")
    write_json(
        p.harness / "acceptance" / "contract.json",
        {"routes": ["/", "/bookmarks", "/api/bookmarks"], "testids": {"/bookmarks": ["bookmark-title-input"]}},
    )
    return p, ledger, i1


def _write_clean_spec_and_hash(p: Project, ledger: Ledger, entry_id: str, check_id: str = "AC-01a") -> Path:
    spec = p.harness / "acceptance" / "bookmarks.spec.ts"
    spec.write_text(
        f'import {{ test, expect }} from "@playwright/test";\n'
        f'test("[{check_id}] user creates bookmark", async ({{ page }}) => {{ expect(true).toBe(true); }});\n'
    )
    ledger.link_check(entry_id, check_id, negative=False, by="verifier")
    record_hashes(p.harness)
    return spec


def _make_passing_artifacts(
    p: Project,
    entry_id: str,
    check_id: str = "AC-01a",
    *,
    report_overrides: dict | None = None,
    verdict_overrides: dict | None = None,
) -> tuple[RunReport, Verdict]:
    sha = p.head()
    ws = git_workspace_hash(p.app)
    chk = CheckResult(
        id=check_id,
        ledger_id=entry_id,
        status="pass",
        kind="behavioral",
        title="user creates bookmark",
    )
    rep_data = {
        "run_id": "run-1",
        "git_sha": sha,
        "workspace_hash": ws,
        "hashes_ok": True,
        "hash_detail": "hashes verified",
        "static_ok": True,
        "static": {
            "typecheck": LayerResult(ok=True, summary="clean"),
            "lint": LayerResult(ok=True, summary="clean"),
            "migrations": LayerResult(ok=True, summary="clean"),
            "build": LayerResult(ok=True, summary="clean"),
        },
        "boot_ok": True,
        "boot_summary": "boot gate passed (3 routes checked)",
        "checks": [chk],
        "regression_ok": True,
        "missing_ledger_checks": [],
        "stub_scan_ok": True,
        "stub_findings": [],
        "potemkin_ok": True,
        "potemkin_findings": [],
        "duration_s": 4.2,
        "evidence_dir": "/runs/run-1/verify",
    }
    if report_overrides:
        rep_data.update(report_overrides)
    report = RunReport(**rep_data)
    write_json(latest_run_report_path(p.harness), report.model_dump())

    ver_data = {
        "git_sha": sha,
        "workspace_hash": ws,
        "overall": "pass",
        "static_ok": True,
        "boot_ok": True,
        "hashes_ok": True,
        "stub_scan_ok": True,
        "regression_ok": True,
        "checks": [chk],
        "missing_ledger_checks": [],
        "stub_findings": [],
        "summary": "All verification checks passed.",
    }
    if verdict_overrides:
        ver_data.update(verdict_overrides)
    verdict = Verdict(**ver_data)
    save_verdict(p.harness, "run-1", verdict)
    return report, verdict


class _StubRunner:
    """In-memory VerificationRunner stand-in for zero-Docker orchestrator tests."""

    def __init__(self, fn) -> None:
        self._fn = fn
        self.calls: list[str] = []

    def run(self, run_id: str) -> RunReport:
        self.calls.append(run_id)
        return self._fn(run_id)


# ------------------------------------------------------------------ 1. Hashing & tamper detection

def test_hash_manifest_verification_and_tamper_detection(tmp_path: Path):
    p, ledger, i1 = _make_approved_project(tmp_path)

    # Missing manifest initially
    res0 = verify_hashes(p.harness)
    assert not res0.ok and not res0.manifest_exists
    with pytest.raises(HashMismatchError):
        assert_hashes_valid(p.harness)

    # Write visible spec, hidden spec, and template.spec.ts (must be ignored!)
    spec = p.harness / "acceptance" / "bookmarks.spec.ts"
    spec.write_text('test("[AC-01a] create bookmark", async () => {});\n')
    hidden = p.harness / "hidden" / "bookmarks.hidden.spec.ts"
    hidden.write_text('test("[AC-01b] apostrophe title", async () => {});\n')
    (p.harness / "acceptance" / "template.spec.ts").write_text('test("template self test", async () => {});\n')

    manifest = record_hashes(p.harness)
    assert "bookmarks.spec.ts" in manifest["acceptance"]
    assert "template.spec.ts" not in manifest["acceptance"]
    assert "bookmarks.hidden.spec.ts" in manifest["hidden"]
    assert "contract.json" in manifest["contract"]
    assert verify_hashes(p.harness).ok
    assert assert_hashes_valid(p.harness).ok

    # Tamper with visible spec -> detected
    spec.write_text('test("[AC-01a] weakened", async () => { /* skipped */ });\n')
    res_mod = verify_hashes(p.harness)
    assert not res_mod.ok
    assert "acceptance/bookmarks.spec.ts" in res_mod.mismatches
    with pytest.raises(HashMismatchError):
        assert_hashes_valid(p.harness)

    # Restore and re-record; tamper with contract.json -> detected
    record_hashes(p.harness)
    (p.harness / "acceptance" / "contract.json").write_text('{"routes": ["/hacked"]}')
    res_contract = verify_hashes(p.harness)
    assert not res_contract.ok
    assert "contract/contract.json" in res_contract.mismatches

    # Re-record; add unrecorded spec -> detected as unexpected
    record_hashes(p.harness)
    extra = p.harness / "acceptance" / "extra.spec.ts"
    extra.write_text('test("[AC-99a] sneaky", async () => {});\n')
    res_extra = verify_hashes(p.harness)
    assert not res_extra.ok
    assert "acceptance/extra.spec.ts" in res_extra.unexpected
    extra.unlink()

    # Delete hidden spec -> detected as missing
    hidden.unlink()
    res_del = verify_hashes(p.harness)
    assert not res_del.ok
    assert "hidden/bookmarks.hidden.spec.ts" in res_del.missing


def test_check_id_extraction_coverage_and_playwright_parser(tmp_path: Path):
    p, ledger, i1 = _make_approved_project(tmp_path)
    spec_text = """
    test("[I-01] [AC-01a-a] create bookmark and verify in DB", async () => {});
    test("[AC-01n] negative: unauthenticated 401", async () => {});
    """
    ids = extract_check_ids_from_spec(spec_text)
    assert "AC-01a-a" in ids and "AC-01n" in ids

    (p.harness / "acceptance" / "app.spec.ts").write_text(spec_text)
    assert check_ledger_coverage(ledger, p.harness / "acceptance") == [i1]

    ledger.link_check(i1, "AC-01a-a", negative=False, by="verifier")
    ledger.link_check(i1, "AC-01n", negative=True, by="verifier")
    assert check_ledger_coverage(ledger, p.harness / "acceptance") == []

    # Playwright report parsing: prefers linked AC-01a-a over I-01, captures symptoms & trace path
    raw_report = {
        "suites": [
            {
                "file": "app.spec.ts",
                "specs": [
                    {
                        "title": "[I-01] [AC-01a-a] create bookmark and verify in DB",
                        "tests": [{"results": [{"status": "passed", "attachments": []}]}],
                    },
                    {
                        "title": "[AC-01n] negative: unauthenticated 401",
                        "tests": [
                            {
                                "results": [
                                    {
                                        "status": "failed",
                                        "error": {"message": "\x1b[31mExpected: 401\nReceived: 200\x1b[0m\n    at app.spec.ts:12"},
                                        "attachments": [
                                            {"name": "trace", "path": "/runner/results/artifacts/ac01n/trace.zip"}
                                        ],
                                    }
                                ]
                            }
                        ],
                    },
                ],
            }
        ]
    }
    parsed = parse_playwright_report(raw_report, ledger, evidence_virtual_prefix="/runs/r1/verify/playwright")
    assert len(parsed) == 2
    assert parsed[0].id == "AC-01a-a"
    assert parsed[0].ledger_id == i1
    assert parsed[0].status == "pass"
    assert parsed[0].kind == "state"
    assert parsed[1].id == "AC-01n"
    assert parsed[1].ledger_id == i1
    assert parsed[1].status == "fail"
    assert parsed[1].kind == "negative"
    assert "Expected: 401" in (parsed[1].symptom or "")
    assert "\x1b" not in (parsed[1].symptom or "")
    assert parsed[1].evidence_path == "/runs/r1/verify/playwright/artifacts/ac01n/trace.zip"


# ------------------------------------------------------------------ 2. Stub & template-leftover scanner

def test_stub_scanner_catches_stubs_and_template_leftovers_but_allows_deferred(tmp_path: Path):
    p, ledger, _ = _make_approved_project(tmp_path)
    i_def = ledger.propose(
        title="Stripe billing export",
        statement="Export billing invoices via Stripe.",
        source="stated",
        category="feature",
    )
    ledger.set_status(i_def, "deferred", by="user", reason="no Stripe key yet")

    # Fresh template has notes scaffolding + TEMPLATE EXAMPLE/PLACEHOLDER markers -> all caught!
    initial_findings = scan_stubs(p.app, ledger)
    kinds = {f.kind for f in initial_findings}
    files = {f.file for f in initial_findings}
    assert "template_leftover" in kinds
    assert "src/app/notes/page.tsx" in files
    assert "src/app/api/notes/route.ts" in files
    assert "src/server/notes.ts" in files
    assert "src/db/schema.ts" in files

    # Remove template notes scaffolding & markers
    for rel in ("src/app/notes/page.tsx", "src/app/api/notes/route.ts", "src/server/notes.ts"):
        (p.app / rel).unlink(missing_ok=True)
    (p.app / "src/db/schema.ts").write_text('export * from "./auth-schema";\n')
    (p.app / "src/app/page.tsx").write_text("export default function Home() { return <main>Bookmarks</main>; }\n")
    assert scan_stubs(p.app, ledger) == []

    # Add production stubs: TODO, FIXME, NotImplemented, mock import, single- & multi-line console-only handlers
    bad = p.app / "src/app/bookmarks/page.tsx"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        'import { items } from "@/lib/mocks";\n'
        "// TODO: wire up real persistence\n"
        "/* FIXME: broken */\n"
        "export function save() { throw new Error('Not implemented yet'); }\n"
        "function handleDelete() {\n"
        "  console.log('delete');\n"
        "}\n"
        "const handleEdit = () => { console.log('edit'); };\n"
        "export default function Page() {\n"
        "  return (\n"
        "    <button onClick={() => {\n"
        "      console.log('clicked');\n"
        "    }}>Click</button>\n"
        "  );\n"
        "}\n"
    )
    bad_findings = scan_stubs(p.app, ledger)
    bad_kinds = {f.kind for f in bad_findings}
    assert {"todo_fixme", "not_implemented", "mock_import", "console_only_handler"} <= bad_kinds
    assert sum(1 for f in bad_findings if f.kind == "console_only_handler") == 3

    # Deferred stub with explicit deferred marker is ALLOWED
    bad.write_text(
        "// Deferred (Stripe billing export): coming soon once Stripe key is provided\n"
        "// TODO: connect Stripe billing export when key is configured\n"
        "export default function Page() {\n"
        "  return <div data-testid=\"deferred-stripe\">Stripe billing export — deferred (coming soon)</div>;\n"
        "}\n"
    )
    assert scan_stubs(p.app, ledger) == []


def test_stub_scanner_allows_notes_when_ledger_requests_notes(tmp_path: Path):
    p = Project.create("notes-app", root=tmp_path)
    ledger = Ledger(p.harness / "intent")
    i1 = ledger.propose(title="Personal notes", statement="Users can create and view notes.", source="stated")
    ledger.set_status(i1, "approved", by="user")
    # Remove TEMPLATE EXAMPLE/PLACEHOLDER comment markers, keep notes files & table
    for f in (p.app / "src").rglob("*.ts*"):
        f.write_text(f.read_text().replace("TEMPLATE EXAMPLE", "App").replace("TEMPLATE PLACEHOLDER", "App"))
    assert scan_stubs(p.app, ledger) == []


# ------------------------------------------------------------------ 3. Verifier permissions (§4.3) & CheckAuthorGuard

def test_verifier_author_and_verify_permissions_and_hash_freeze(tmp_path: Path):
    p, ledger, i1 = _make_approved_project(tmp_path)
    stack = Stack(p)
    tracer = Tracer(p.harness)
    sup = Supervisor(stack, tracer)
    steering = SteeringQueue()
    budget = BudgetGuard(tracer, lambda: 5.0)
    settings = Settings(check_mode="contract")  # this test exercises the pre-build author path

    # Author subagent: tries forbidden writes (/app, /intent, /acceptance/contract.json, /acceptance/hashes.json,
    # /acceptance/template.spec.ts), then writes a valid spec, links check, and returns AuthoringResult.
    spec_content = (
        'import { test, expect } from "@playwright/test";\n'
        'test("[AC-01a] create bookmark", async ({ page }) => { expect(true).toBe(true); });\n'
    )
    author_m = ScriptedModel(
        label="verifier_author",
        script=[
            ai(
                "",
                call("read_file", file_path="/acceptance/contract.json"),
                call("read_file", file_path="/app/src/app/page.tsx"),
                call("write_file", file_path="/app/src/app/hack.tsx", content="export default 1;"),
                call("write_file", file_path="/intent/ledger.json", content="{}"),
                call("write_file", file_path="/acceptance/contract.json", content="{}"),
                call("write_file", file_path="/acceptance/hashes.json", content="{}"),
                call("write_file", file_path="/acceptance/template.spec.ts", content="// bad"),
                call("write_file", file_path="/acceptance/checks.sha256", content="junk"),
            ),
            ai(
                "",
                call("write_file", file_path="/acceptance/bookmarks.spec.ts", content=spec_content),
                call("write_file", file_path="/hidden/bookmarks.hidden.spec.ts", content='test("[AC-01b] hidden", async () => {});\n'),
                call("write_file", file_path="/runs/author-note.txt", content="ok"),
                call("ledger_link_check", id=i1, check_id="AC-01a", negative=False),
            ),
            ai("", call("ledger_view")),
            ai("", call("ledger_view")),  # repeat #2 -> blocked by VerifierRepeatGuard directing to AuthoringResult!
            ai(
                "",
                call(
                    "AuthoringResult",
                    spec_files=["/acceptance/bookmarks.spec.ts"],
                    checks=[{"check_id": "AC-01a", "ledger_id": i1, "kind": "behavioral", "file_path": "/acceptance/bookmarks.spec.ts"}],
                    summary="Authored AC-01a for I-01.",
                ),
            ),
            # Second invocation of verifier_author attempts to overwrite already-frozen spec -> blocked!
            ai("", call("write_file", file_path="/acceptance/bookmarks.spec.ts", content="// tampered")),
            ai("", call("AuthoringResult", spec_files=[], checks=[], summary="Blocked overwrite.")),
        ],
    )

    # Post-build verifier subagent: tries forbidden writes to /app, /intent, /acceptance, /hidden; writes /runs;
    # runs run_verification; returns passing Verdict.
    sha = p.head()
    ws = git_workspace_hash(p.app)
    stub_runner = _StubRunner(
        lambda run_id: _make_passing_artifacts(p, i1, "AC-01a")[0]
    )
    verify_m = ScriptedModel(
        label="verifier",
        script=[
            ai(
                "",
                call("read_file", file_path="/acceptance/bookmarks.spec.ts"),
                call("read_file", file_path="/hidden/bookmarks.hidden.spec.ts"),
                call("write_file", file_path="/app/src/app/hack2.tsx", content="bad"),
                call("write_file", file_path="/intent/ledger.json", content="bad"),
                call("write_file", file_path="/acceptance/bookmarks.spec.ts", content="bad"),
                call("write_file", file_path="/hidden/bookmarks.hidden.spec.ts", content="bad"),
                call("write_file", file_path="/runs/verify-note.txt", content="allowed"),
                call("run_verification"),
            ),
            ai(
                "",
                call(
                    "Verdict",
                    git_sha=sha[:12],  # short prefix normalized by VerdictRecorder!
                    workspace_hash=ws[:12],
                    overall="pass",
                    static_ok=True,
                    boot_ok=True,
                    hashes_ok=True,
                    stub_scan_ok=True,
                    regression_ok=True,
                    checks=[{"id": "AC-01a", "ledger_id": i1, "status": "pass", "kind": "behavioral", "title": "create bookmark"}],
                    missing_ledger_checks=[],
                    stub_findings=[],
                    summary="All green.",
                ),
            ),
        ],
    )

    # Use a router model so author_spec gets author_m and verify_spec gets verify_m via separate builds,
    # OR drive both via one shared verifier_model script in sequence:
    combined_verifier = ScriptedModel(label="verifier_both", script=author_m.script + verify_m.script)
    orch_m = ScriptedModel(
        label="orch",
        script=[
            ai("", call("task", description="Author checks for I-01", subagent_type="verifier_author")),
            ai("", call("task", description="Try overwriting frozen spec", subagent_type="verifier_author")),
            ai("", call("task", description="Verify the built app", subagent_type="verifier")),
            ai("Verified and complete."),
        ],
    )

    async def run():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, steering, budget,
            Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_m,
            builder_model=ScriptedModel(label="builder", script=[]),
            verifier_model=combined_verifier,
            verification_runner=stub_runner,  # type: ignore[arg-type]
            post_edit_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Author checks and verify.")]},
            {"configurable": {"thread_id": "t-perm"}},
        )

    asyncio.run(run())

    # Forbidden writes never happened
    assert not (p.app / "src/app/hack.tsx").exists()
    assert not (p.app / "src/app/hack2.tsx").exists()
    assert not (p.harness / "acceptance/template.spec.ts").exists()
    assert not (p.harness / "acceptance/checks.sha256").exists()
    assert any(
        isinstance(m, ToolMessage) and "Blocked repeated call to `ledger_view`" in str(m.content) and "AuthoringResult" in str(m.content)
        for m in combined_verifier.seen[4]
    )
    assert json.loads((p.harness / "acceptance/contract.json").read_text())["routes"] == ["/", "/bookmarks", "/api/bookmarks"]

    # Allowed writes & hash freeze succeeded, and frozen spec was NOT overwritten
    assert (p.harness / "acceptance/bookmarks.spec.ts").read_text() == spec_content
    assert (p.harness / "hidden/bookmarks.hidden.spec.ts").exists()
    assert (p.harness / "runs/author-note.txt").read_text() == "ok"
    assert (p.harness / "runs/verify-note.txt").read_text() == "allowed"
    assert verify_hashes(p.harness).ok

    # Check linked & ledger entry promoted to done by gate
    assert "AC-01a" in ledger.entries[i1].acceptance
    assert ledger.entries[i1].status == "done"
    assert ledger.entries[i1].history[-1].by == "gate"

    # Saved Verdict normalized full git_sha & workspace_hash
    saved = load_latest_verdict(p.harness)
    assert saved is not None
    assert saved.git_sha == sha
    assert saved.workspace_hash == ws


# ------------------------------------------------------------------ 4. Verdict validation, 1 repair retry & malformed = gate failure (A#22)

def test_verdict_validation_repair_retry_and_malformed_gate_failure(tmp_path: Path):
    assert validate_verdict({"not": "a verdict"}) is None
    assert validate_verdict("{broken json") is None

    p, ledger, i1 = _make_approved_project(tmp_path)
    _write_clean_spec_and_hash(p, ledger, i1, "AC-01a")
    sha = p.head()
    ws = git_workspace_hash(p.app)

    stack = Stack(p)
    tracer = Tracer(p.harness)
    sup = Supervisor(stack, tracer)
    steering = SteeringQueue()
    budget = BudgetGuard(tracer, lambda: 5.0)
    settings = Settings()

    stub_runner = _StubRunner(lambda run_id: _make_passing_artifacts(p, i1, "AC-01a")[0])

    # Case A: First Verdict call is malformed (missing required fields + bad overall), repair succeeds on 2nd call
    verifier_repair_ok = ScriptedModel(
        label="verifier_repair",
        script=[
            ai("", call("run_verification")),
            ai("", call("Verdict", overall="maybe")),  # invalid -> triggers 1 repair retry
            ai(
                "",
                call(
                    "Verdict",
                    git_sha=sha,
                    workspace_hash=ws,
                    overall="pass",
                    static_ok=True,
                    boot_ok=True,
                    hashes_ok=True,
                    stub_scan_ok=True,
                    regression_ok=True,
                    checks=[{"id": "AC-01a", "ledger_id": i1, "status": "pass", "kind": "behavioral", "title": "ok"}],
                    missing_ledger_checks=[],
                    stub_findings=[],
                    summary="Repaired valid verdict.",
                ),
            ),
        ],
    )
    orch_a = ScriptedModel(
        label="orch_a",
        script=[
            ai("", call("task", description="Verify", subagent_type="verifier")),
            ai("All checks passed after repair."),
        ],
    )

    async def run_a():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, steering, budget,
            Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_a,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=verifier_repair_ok,
            verification_runner=stub_runner,  # type: ignore[arg-type]
            post_edit_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Verify")]},
            {"configurable": {"thread_id": "t-rep-ok"}},
        )

    asyncio.run(run_a())
    # Confirm model saw the Pydantic repair prompt on its 3rd call
    assert any(
        isinstance(m, ToolMessage) and "repair attempt 1/1" in str(m.content)
        for m in verifier_repair_ok.seen[-1]
    )
    assert load_latest_verdict(p.harness) is not None
    assert evaluate_gate(p, ledger).passed
    assert ledger.entries[i1].status == "done"

    # Case B: Two consecutive malformed Verdicts -> fails loudly, clears latest_verdict, gate FAILS (A#22)
    verifier_malformed = ScriptedModel(
        label="verifier_bad",
        script=[
            ai("", call("Verdict", overall="bogus_1")),  # attempt 1 -> repair message
            ai("", call("Verdict", overall="bogus_2")),  # attempt 2 -> exceeds max_repairs=1 -> fatal
        ],
    )
    orch_b = ScriptedModel(
        label="orch_b",
        script=[
            ai("", call("task", description="Verify again", subagent_type="verifier")),
            ai("Verifier failed to return valid Verdict."),
        ],
    )

    async def run_b():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, steering, budget,
            Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_b,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=verifier_malformed,
            verification_runner=stub_runner,  # type: ignore[arg-type]
            post_edit_enabled=False,
            done_gate_enabled=False,  # inspect gate directly after malformed verifier call
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Re-verify")]},
            {"configurable": {"thread_id": "t-rep-bad"}},
        )

    asyncio.run(run_b())
    assert load_latest_verdict(p.harness) is None
    gate_b = evaluate_gate(p, ledger)
    assert not gate_b.passed
    assert any("Condition 1 (Verdict)" in f for f in gate_b.failures)


def test_harness_overrides_optimistic_verdict_when_run_report_failed(tmp_path: Path):
    p, ledger, i1 = _make_approved_project(tmp_path)
    _write_clean_spec_and_hash(p, ledger, i1, "AC-01a")
    sha = p.head()
    ws = git_workspace_hash(p.app)
    stack = Stack(p)
    tracer = Tracer(p.harness)
    sup = Supervisor(stack, tracer)
    steering = SteeringQueue()
    budget = BudgetGuard(tracer, lambda: 5.0)
    settings = Settings()

    def failing_run(run_id: str) -> RunReport:
        rep, _ = _make_passing_artifacts(
            p, i1, "AC-01a",
            report_overrides={"static_ok": False, "static": {"typecheck": LayerResult(ok=False, summary="TS2304")}},
        )
        # Don't leave a pre-seeded passing verdict
        latest_verdict_path(p.harness).unlink(missing_ok=True)
        return rep

    # Model falsely claims overall="pass" despite failing RunReport!
    optimistic_verifier = ScriptedModel(
        label="optimistic",
        script=[
            ai("", call("run_verification")),
            ai(
                "",
                call(
                    "Verdict",
                    git_sha=sha,
                    workspace_hash=ws,
                    overall="pass",
                    static_ok=True,
                    boot_ok=True,
                    hashes_ok=True,
                    stub_scan_ok=True,
                    regression_ok=True,
                    checks=[{"id": "AC-01a", "ledger_id": i1, "status": "pass", "kind": "behavioral", "title": "ok"}],
                    missing_ledger_checks=[],
                    stub_findings=[],
                    summary="Looks good to me!",
                ),
            ),
        ],
    )
    orch = ScriptedModel(
        label="orch",
        script=[
            ai("", call("task", description="Verify", subagent_type="verifier")),
            ai("Done"),
        ],
    )

    async def run():
        agent = await build_orchestrator(
            p, stack, sup, ledger, settings, tracer, steering, budget,
            Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=optimistic_verifier,
            verification_runner=_StubRunner(failing_run),  # type: ignore[arg-type]
            post_edit_enabled=False,
            done_gate_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Verify")]},
            {"configurable": {"thread_id": "t-override"}},
        )

    asyncio.run(run())
    saved = load_latest_verdict(p.harness)
    assert saved is not None
    assert saved.overall == "fail"
    assert not saved.static_ok
    assert "harness override" in saved.summary
    assert ledger.entries[i1].status == "approved"  # NOT promoted to done!
    assert not evaluate_gate(p, ledger).passed


# ------------------------------------------------------------------ 5. DoneGate: all 7 conditions, read-only bypass, safety cap

def test_evaluate_gate_checks_all_7_conditions(tmp_path: Path):
    p, ledger, i1 = _make_approved_project(tmp_path)
    spec = _write_clean_spec_and_hash(p, ledger, i1, "AC-01a")

    # Baseline: all 7 conditions pass
    _make_passing_artifacts(p, i1, "AC-01a")
    assert evaluate_gate(p, ledger).passed

    # Condition 1a: missing verdict
    latest_verdict_path(p.harness).unlink()
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 1 (Verdict)" in f for f in g.failures)

    # Condition 1b: stale git_sha
    _make_passing_artifacts(p, i1, "AC-01a", verdict_overrides={"git_sha": "0" * 40})
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("does not match current HEAD" in f for f in g.failures)

    # Condition 1c: stale workspace_hash (app edited after verdict)
    _make_passing_artifacts(p, i1, "AC-01a")
    (p.app / "src/app/page.tsx").write_text("// modified after verify\n")
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("stale" in f.lower() for f in g.failures)

    # Re-baseline on current workspace
    _make_passing_artifacts(p, i1, "AC-01a")
    assert evaluate_gate(p, ledger).passed

    # Condition 2: unlinked approved ledger entry
    i2 = ledger.propose(title="Delete bookmark", statement="Users can delete bookmarks.", source="stated")
    ledger.set_status(i2, "approved", by="user")
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 2 (Ledger coverage)" in f and i2 in f for f in g.failures)
    ledger.set_status(i2, "deferred", by="user", reason="later")
    assert evaluate_gate(p, ledger).passed

    # Condition 3: tampered spec hash
    spec.write_text('test("[AC-01a] tampered", async () => {});\n')
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 3 (Hashes)" in f for f in g.failures)
    record_hashes(p.harness)
    assert evaluate_gate(p, ledger).passed

    # Condition 4: failing regression check
    failed_chk = CheckResult(id="AC-01a", ledger_id=i1, status="fail", kind="behavioral", title="x", symptom="boom")
    _make_passing_artifacts(p, i1, "AC-01a", report_overrides={"checks": [failed_chk], "regression_ok": False})
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 4 (Regression)" in f for f in g.failures)

    # Condition 5: boot/runtime failure (URL secret leak / console error)
    _make_passing_artifacts(
        p, i1, "AC-01a",
        report_overrides={"boot_ok": False, "url_secret_leaks": ["/sign-in: password=[REDACTED]"]},
    )
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 5 (Boot/Runtime)" in f for f in g.failures)

    # Condition 6: static layer failure
    _make_passing_artifacts(
        p, i1, "AC-01a",
        report_overrides={"static_ok": False, "static": {"build": LayerResult(ok=False, summary="next build failed")}},
    )
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 6 (Static)" in f for f in g.failures)

    # Condition 7a: stub scan failure
    _make_passing_artifacts(
        p, i1, "AC-01a",
        report_overrides={"stub_scan_ok": False, "stub_findings": ["src/app/page.tsx:1 [todo_fixme] // TODO"]},
    )
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 7 (Stub scan)" in f for f in g.failures)

    # Condition 7b: Potemkin probe failure
    _make_passing_artifacts(
        p, i1, "AC-01a",
        report_overrides={"potemkin_ok": False, "potemkin_findings": ["/bookmarks: dead link placeholder (#)"]},
    )
    g = evaluate_gate(p, ledger)
    assert not g.passed and any("Condition 7 (Potemkin probes)" in f for f in g.failures)

    # Clean pass promotes approved -> done by gate
    _make_passing_artifacts(p, i1, "AC-01a")
    promoted = promote_verified_ledger_entries(p, ledger)
    assert promoted == [i1]
    assert ledger.entries[i1].status == "done"


def test_done_gate_blocks_premature_completion_allows_readonly_chat_and_caps_loops(tmp_path: Path):
    # 1. Read-only chat turn with NO approved ledger entries and NO /app edits passes right through
    p_chat = Project.create("chat-only", root=tmp_path)
    ledger_chat = Ledger(p_chat.harness / "intent")
    tracer_chat = Tracer(p_chat.harness)
    stack_chat = Stack(p_chat)
    sup_chat = Supervisor(stack_chat, tracer_chat)
    gate_box: list = []

    orch_chat = ScriptedModel(label="chat", script=[ai("Here is how the template is structured.")])

    async def run_chat():
        agent = await build_orchestrator(
            p_chat, stack_chat, sup_chat, ledger_chat, Settings(), tracer_chat, SteeringQueue(),
            BudgetGuard(tracer_chat, lambda: 5.0), Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_chat,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=ScriptedModel(label="v", script=[]),
            on_done_gate=gate_box.append,
            post_edit_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Explain the folder layout")]},
            {"configurable": {"thread_id": "t-chat"}},
        )

    res_chat = asyncio.run(run_chat())
    assert len(orch_chat.seen) == 1
    assert gate_box[0].rejections == 0
    assert "folder" not in res_chat["messages"][-1].content or "template" in res_chat["messages"][-1].content

    # 2. Premature completion on build turn is blocked by DoneGate, then passes after verification
    p, ledger, i1 = _make_approved_project(tmp_path)
    _write_clean_spec_and_hash(p, ledger, i1, "AC-01a")
    sha, ws = p.head(), git_workspace_hash(p.app)
    tracer = Tracer(p.harness)
    stack = Stack(p)
    sup = Supervisor(stack, tracer)
    gate_box2: list = []

    stub_runner = _StubRunner(lambda run_id: _make_passing_artifacts(p, i1, "AC-01a")[0])
    verifier_m = ScriptedModel(
        label="v",
        script=[
            ai("", call("run_verification")),
            ai(
                "",
                call(
                    "Verdict",
                    git_sha=sha,
                    workspace_hash=ws,
                    overall="pass",
                    static_ok=True,
                    boot_ok=True,
                    hashes_ok=True,
                    stub_scan_ok=True,
                    regression_ok=True,
                    checks=[{"id": "AC-01a", "ledger_id": i1, "status": "pass", "kind": "behavioral", "title": "ok"}],
                    missing_ledger_checks=[],
                    stub_findings=[],
                    summary="Green.",
                ),
            ),
        ],
    )
    orch_build = ScriptedModel(
        label="orch_build",
        script=[
            ai("Everything looks done!"),  # premature no-tool-call claim -> BLOCKED by DoneGate!
            ai("", call("task", description="Run verifier", subagent_type="verifier")),
            ai("Verified and complete!"),  # now DoneGate passes!
        ],
    )

    async def run_build():
        agent = await build_orchestrator(
            p, stack, sup, ledger, Settings(), tracer, SteeringQueue(),
            BudgetGuard(tracer, lambda: 5.0), Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_build,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=verifier_m,
            verification_runner=stub_runner,  # type: ignore[arg-type]
            on_done_gate=gate_box2.append,
            post_edit_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Build and verify bookmarks")]},
            {"configurable": {"thread_id": "t-build"}},
        )

    asyncio.run(run_build())
    assert len(orch_build.seen) == 3
    assert any("DoneGate BLOCKED" in str(m.content) for m in orch_build.seen[1])
    assert gate_box2[0].last_result is not None and gate_box2[0].last_result.passed
    assert not gate_box2[0].blocked_exhausted
    assert ledger.entries[i1].status == "done"

    # 3. Consecutive-rejection safety cap escalates cleanly instead of looping forever
    p_cap, ledger_cap, _ = _make_approved_project(tmp_path / "cap")
    tracer_cap = Tracer(p_cap.harness)
    stack_cap = Stack(p_cap)
    sup_cap = Supervisor(stack_cap, tracer_cap)
    gate_box3: list = []
    orch_stuck = ScriptedModel(label="stuck", script=[ai(f"Still done #{k}!") for k in range(6)])

    async def run_cap():
        agent = await build_orchestrator(
            p_cap, stack_cap, sup_cap, ledger_cap, Settings(), tracer_cap, SteeringQueue(),
            BudgetGuard(tracer_cap, lambda: 5.0), Profile(kind="developer"), InMemorySaver(),
            orchestrator_model=orch_stuck,
            builder_model=ScriptedModel(label="b", script=[]),
            verifier_model=ScriptedModel(label="v", script=[]),
            on_done_gate=gate_box3.append,
            max_gate_rejections=2,
            post_edit_enabled=False,
        )
        return await agent.ainvoke(
            {"messages": [HumanMessage(content="Build")]},
            {"configurable": {"thread_id": "t-cap"}},
        )

    asyncio.run(run_cap())
    assert gate_box3[0].blocked_exhausted is True
    assert len(orch_stuck.seen) == 3  # initial + 2 retries, then stops cleanly


# ------------------------------------------------------------------ 6. Results table, /checks command, toolbar & commit SHA link

def test_results_table_checks_command_toolbar_and_commit_sha_link(tmp_path: Path):
    assert "/checks" not in LATER

    p, ledger, i1 = _make_approved_project(tmp_path)
    _write_clean_spec_and_hash(p, ledger, i1, "AC-01a")
    console = Console(record=True, width=160)
    sess = Session(p, Settings(), Profile(kind="developer"), console)
    sess.ledger = ledger

    # Before any verdict: /checks reports none, toolbar omits checks
    asyncio.run(sess.command("/checks"))
    assert "No verification run yet." in console.export_text()
    assert "checks" not in str(sess._toolbar().value)

    # Render a mixed verdict (pass + fail + stub + missing)
    v = Verdict(
        git_sha=p.head(),
        workspace_hash=git_workspace_hash(p.app),
        overall="fail",
        static_ok=True,
        boot_ok=False,
        hashes_ok=True,
        stub_scan_ok=False,
        regression_ok=False,
        checks=[
            CheckResult(id="AC-01a", ledger_id=i1, status="pass", kind="state", title="create bookmark"),
            CheckResult(
                id="AC-01n",
                ledger_id=i1,
                status="fail",
                kind="negative",
                title="unauthenticated 401",
                symptom="expected 401, got 200",
                evidence_path="/runs/r1/verify/playwright/ac01n.trace.zip",
            ),
        ],
        missing_ledger_checks=[],
        stub_findings=["src/app/page.tsx:4 [todo_fixme] // TODO: wire up"],
        summary="Negative check and boot failed.",
    )
    console.print(render_results_table(v, ledger=ledger, turn_cost_usd=0.0421))
    out = console.export_text()
    compact = "".join(out.split())
    assert "Checks 1/2" in out
    assert "$0.0421 this turn" in out
    assert "AC-01a" in out and "✓" in out
    assert "AC-01n" in out and "✗" in out and "expected 401, got 200" in out
    assert "runs/r1/verify/playwright/ac01n.trace.zip" in compact
    assert "[todo_fixme]" in out and "TODO: wire up" in out
    assert "boot" in out

    # Persist verdict, verify /checks displays it and toolbar shows checks 1/2
    save_verdict(p.harness, "r1", v)
    asyncio.run(sess.command("/checks"))
    assert "Checks 1/2" in console.export_text()
    assert "checks 1/2" in str(sess._toolbar().value)

    # Verify update_verdict_commit_sha keeps gate passing after turn commit
    (p.app / "src/app/page.tsx").write_text("export default function Home() { return <main>Bookmarks</main>; }\n")
    _make_passing_artifacts(p, i1, "AC-01a")
    assert evaluate_gate(p, ledger).passed
    new_sha = p.commit_turn("turn 1: bookmarks")
    assert new_sha is not None
    # Before linking commit SHA, git_sha differs from new HEAD
    assert not evaluate_gate(p, ledger).passed
    update_verdict_commit_sha(p, "run-1", new_sha)
    assert evaluate_gate(p, ledger).passed


def test_autolink_checks_named_after_ledger_entries(tmp_path):
    from appbuilder.checks import autolink_checks
    from appbuilder.ledger import Ledger
    led = Ledger(tmp_path / "intent")
    for t in ("Reading list exists", "Private books"):
        e = led.propose(title=t, statement=t, source="stated", by="intent"); led.set_status(e, "approved", by="user")
    acc = tmp_path / "acceptance"; acc.mkdir()
    (acc / "app.spec.ts").write_text('test("[I-01] reading list is shown", async () => {});\n'
                                     'test("[I-02] negative: other user cannot see my books", async () => {});\n'
                                     'test("[I-99] entry that does not exist", async () => {});\n'
                                     'test("[AC-01a] already-style id", async () => {});\n')
    assert autolink_checks(led, acc) == ["I-01", "I-02"]
    assert led.entries["I-01"].acceptance == ["I-01"] and led.entries["I-02"].negative == ["I-02"]
    assert autolink_checks(led, acc) == []          # idempotent
