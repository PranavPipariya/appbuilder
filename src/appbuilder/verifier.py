"""Structured Verdict, Verifier subagents (pre-build check authoring + post-build verification),
DoneGate middleware (brief §6.3–6.4, §8, addendum A#3, A#11, A#22), and the Rich results table.

Separation of powers (§4.3):
- `verifier_author`: pre-build check authoring from approved ledger + contract.json; can write
  `/acceptance/*.spec.ts`, `/hidden/*.spec.ts`, `/runs/**`; DENIED write to `/app/**`, `/intent/**`,
  `/acceptance/contract.json`, `/acceptance/hashes.json`. Auto-freezes hashes on completion.
- `verifier`: post-build verification; `/acceptance/**` and `/hidden/**` are strictly READ-ONLY;
  runs deterministic `run_verification()`, returns structured `Verdict` via `ToolStrategy` with
  1 repair retry (malformed = gate failure, A#22).
- `DoneGate`: orchestrator middleware that blocks premature completion (no-tool-call AIMessage)
  until all 7 harness-verified gate conditions hold.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from deepagents import FilesystemPermission
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.subagents import SubAgent
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, Field, ValidationError
from rich.console import Group
from rich.markup import escape as rich_escape
from rich.table import Table
from rich.text import Text

from .checks import (
    autolink_checks,
    CheckResult,
    RunReport,
    VerificationRunner,
    check_ledger_coverage,
    hashes_path,
    list_spec_files,
    record_hashes,
    verify_hashes,
)
from .config import Settings, write_json
from .guards import git_workspace_hash
from .ledger import Ledger, LedgerInjection, ledger_tools
from .models import role_stack
from .redact import REDACTOR
from .stack import Stack
from .trace import BudgetGuard, Tracer
from .workspace import Project


# ------------------------------------------------------------------ schemas (A#11, A#22)

class Verdict(BaseModel):
    """Structured return contract for the verifier subagent (brief §6.4, A#11, A#22)."""

    git_sha: str
    workspace_hash: str = ""
    overall: Literal["pass", "fail"]
    static_ok: bool
    boot_ok: bool
    hashes_ok: bool
    stub_scan_ok: bool
    regression_ok: bool
    checks: list[CheckResult] = Field(default_factory=list)
    missing_ledger_checks: list[str] = Field(default_factory=list)
    stub_findings: list[str] = Field(default_factory=list)
    summary: str


class AuthoredCheck(BaseModel):
    check_id: str = Field(description="Check ID matching the Playwright test title, e.g. AC-01a or AC-01n")
    ledger_id: str = Field(description="Ledger entry ID this check verifies, e.g. I-01")
    kind: Literal["behavioral", "state", "negative"]
    file_path: str = Field(description="Virtual path of the spec file, e.g. /acceptance/bookmarks.spec.ts")


class AuthoringResult(BaseModel):
    """Structured return contract for pre-build check authoring."""

    spec_files: list[str] = Field(default_factory=list)
    checks: list[AuthoredCheck] = Field(default_factory=list)
    summary: str


@dataclass
class GateResult:
    passed: bool
    failures: list[str] = field(default_factory=list)
    verdict: Verdict | None = None
    run_report: RunReport | None = None


# ------------------------------------------------------------------ structured-output validation & 1 repair retry (A#22)

def make_repair_strategy(
    schema: type[BaseModel],
    *,
    max_repairs: int = 1,
    on_fatal: Callable[[Exception], None] | None = None,
) -> tuple[ToolStrategy[Any], Callable[[], None]]:
    """ToolStrategy with bounded structured-output validation repair (A#22).

    On the first validation failure, returns the Pydantic validation error to the model
    for one repair attempt. On subsequent failures, invokes `on_fatal` (if provided) and
    raises loudly so malformed output never passes silently.
    """
    state = {"attempts": 0}

    def reset() -> None:
        state["attempts"] = 0

    def handle_error(exc: Exception) -> str:
        state["attempts"] += 1
        if state["attempts"] > max_repairs:
            if on_fatal is not None:
                on_fatal(exc)
            raise exc
        return (
            f"Structured output validation failed for `{schema.__name__}` (repair attempt "
            f"{state['attempts']}/{max_repairs}):\n{REDACTOR.text(str(exc))[:1200]}\n\n"
            f"Fix every validation error above and call `{schema.__name__}` again with valid arguments."
        )

    return ToolStrategy(schema, handle_errors=handle_error), reset


def validate_verdict(raw: Any) -> Verdict | None:
    """Validate an arbitrary payload as a Verdict. Malformed output returns None (gate failure, A#22)."""
    if isinstance(raw, Verdict):
        return raw
    try:
        if isinstance(raw, str):
            return Verdict.model_validate_json(raw)
        if isinstance(raw, dict):
            return Verdict.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return None
    return None


# ------------------------------------------------------------------ verdict & report persistence

def latest_verdict_path(harness_dir: Path) -> Path:
    return harness_dir / "runs" / "latest_verdict.json"


def latest_run_report_path(harness_dir: Path) -> Path:
    return harness_dir / "runs" / "latest_run_report.json"


def save_verdict(harness_dir: Path, run_id: str, verdict: Verdict) -> Path:
    run_path = harness_dir / "runs" / run_id / "verdict.json"
    data = verdict.model_dump()
    write_json(run_path, data)
    write_json(latest_verdict_path(harness_dir), data)
    return run_path


def load_latest_verdict(harness_dir: Path) -> Verdict | None:
    p = latest_verdict_path(harness_dir)
    if not p.is_file():
        return None
    try:
        return Verdict.model_validate_json(p.read_text())
    except (ValidationError, OSError, ValueError):
        return None


def load_latest_run_report(harness_dir: Path) -> RunReport | None:
    p = latest_run_report_path(harness_dir)
    if not p.is_file():
        return None
    try:
        return RunReport.model_validate_json(p.read_text())
    except (ValidationError, OSError, ValueError):
        return None


def update_verdict_commit_sha(project: Project, run_id: str, new_sha: str) -> None:
    """After a verified turn is committed cleanly, link the saved Verdict/RunReport to the turn's commit SHA.

    Only updates if the committed tree hash still matches `workspace_hash` (zero drift).
    """
    ws_now = git_workspace_hash(project.app)
    for path in (
        project.harness / "runs" / run_id / "verdict.json",
        latest_verdict_path(project.harness),
    ):
        if path.is_file():
            try:
                v = Verdict.model_validate_json(path.read_text())
                if not v.workspace_hash or v.workspace_hash == ws_now:
                    v = v.model_copy(update={"git_sha": new_sha, "workspace_hash": ws_now})
                    write_json(path, v.model_dump())
            except (ValidationError, OSError, ValueError):
                pass
    for path in (
        project.harness / "runs" / run_id / "verify" / "run_report.json",
        latest_run_report_path(project.harness),
    ):
        if path.is_file():
            try:
                r = RunReport.model_validate_json(path.read_text())
                if r.workspace_hash == ws_now:
                    r = r.model_copy(update={"git_sha": new_sha})
                    write_json(path, r.model_dump())
            except (ValidationError, OSError, ValueError):
                pass


# ------------------------------------------------------------------ 7-condition gate evaluator (§6.4, A#3)

def evaluate_gate(project: Project, ledger: Ledger) -> GateResult:
    """Evaluate all 7 DoneGate conditions strictly against harness-owned artifacts (brief §6.4)."""
    failures: list[str] = []
    cur_sha = project.head()
    cur_ws = git_workspace_hash(project.app)

    verdict = load_latest_verdict(project.harness)
    report = load_latest_run_report(project.harness)

    # Condition 1: Latest Verdict exists, is valid, overall=pass, and matches current git/tree state
    if verdict is None:
        failures.append("Condition 1 (Verdict): no valid Verdict exists yet (or latest Verdict was malformed).")
    else:
        if verdict.overall != "pass":
            failures.append(f"Condition 1 (Verdict): latest Verdict overall is '{verdict.overall}' ({verdict.summary[:160]}).")
        if verdict.git_sha != cur_sha:
            failures.append(f"Condition 1 (Verdict): Verdict git_sha ({verdict.git_sha[:10]}) does not match current HEAD ({cur_sha[:10]}).")
        if verdict.workspace_hash and verdict.workspace_hash != cur_ws:
            failures.append("Condition 1 (Verdict): app/ files changed after the latest Verdict was produced (stale workspace hash). Re-run verifier.")

    if report is None:
        failures.append("Condition 1 (RunReport): no harness RunReport exists yet. Run verifier (`run_verification`).")
    elif report.workspace_hash != cur_ws or report.git_sha != cur_sha:
        failures.append("Condition 1 (RunReport): latest harness RunReport is stale relative to current app/ workspace. Re-run verifier.")

    # Condition 3: Acceptance (+ hidden) hashes match recorded manifest
    hres = verify_hashes(project.harness)
    if not hres.ok:
        failures.append(f"Condition 3 (Hashes): {hres.summary()}.")
    elif verdict is not None and not verdict.hashes_ok:
        failures.append("Condition 3 (Hashes): Verdict reported hashes_ok=False.")

    # Condition 2: Every approved (non-deferred) ledger entry has >=1 passing visible check (and hidden if any)
    acc_dir = project.harness / "acceptance"
    missing_spec_entries = check_ledger_coverage(ledger, acc_dir, include_done=True)
    active_entries = ledger.by_status("approved", "done")
    passed_check_ids = {
        c.id for c in (report.checks if report is not None and report.workspace_hash == cur_ws else [])
        if c.status == "pass"
    }
    unverified_entries: list[str] = []
    for e in active_entries:
        if e.id in missing_spec_entries or not e.checks or not any(cid in passed_check_ids for cid in e.checks):
            unverified_entries.append(e.id)
    if unverified_entries:
        failures.append(
            f"Condition 2 (Ledger coverage): ledger entries without a passing visible check: {', '.join(unverified_entries)}."
        )
    hidden_failed = sorted({c.ledger_id or c.id for c in (report.hidden_checks if report is not None and report.workspace_hash == cur_ws else [])
                            if c.status != "pass"})
    if hidden_failed:
        failures.append(f"Condition 2 (Hidden variants): hidden variants failing for {', '.join(hidden_failed)} "
                        "(symptoms in the run report; the same behavior must hold for other data).")
    if verdict is not None and verdict.missing_ledger_checks:
        failures.append(f"Condition 2 (Ledger coverage): Verdict reported missing_ledger_checks={verdict.missing_ledger_checks}.")

    # Condition 4: Full regression suite green
    if report is not None and report.workspace_hash == cur_ws:
        if not report.regression_ok:
            failed = [f"{c.id} ({c.symptom or c.status})" for c in report.checks if c.status != "pass"]
            detail = "; ".join(failed[:5]) if failed else "no visible checks ran"
            failures.append(f"Condition 4 (Regression): full visible check suite is NOT green: {detail}.")
    elif verdict is not None and not verdict.regression_ok:
        failures.append("Condition 4 (Regression): Verdict reported regression_ok=False.")

    # Condition 5: Boot/runtime layer clean on all routes
    if report is not None and report.workspace_hash == cur_ws:
        if not report.boot_ok:
            parts = [report.boot_summary]
            if report.console_errors:
                parts.append(f"console_errors={report.console_errors[:2]}")
            if report.page_errors:
                parts.append(f"page_errors={report.page_errors[:2]}")
            if report.failed_requests:
                parts.append(f"failed_requests={report.failed_requests[:2]}")
            if report.url_secret_leaks:
                parts.append(f"url_secret_leaks={report.url_secret_leaks[:2]}")
            failures.append(f"Condition 5 (Boot/Runtime): {' | '.join(parts)}.")
    elif verdict is not None and not verdict.boot_ok:
        failures.append("Condition 5 (Boot/Runtime): Verdict reported boot_ok=False.")

    # Condition 6: Static layer green (typecheck, lint, next build, migrations)
    if report is not None and report.workspace_hash == cur_ws:
        if not report.static_ok:
            bad_layers = [f"{k}: {v.summary}" for k, v in report.static.items() if not v.ok]
            failures.append(f"Condition 6 (Static): {'; '.join(bad_layers) or 'static layer failed'}.")
    elif verdict is not None and not verdict.static_ok:
        failures.append("Condition 6 (Static): Verdict reported static_ok=False.")

    # Condition 7: Stub & Potemkin scan clean outside deferred entries
    if report is not None and report.workspace_hash == cur_ws:
        if not report.stub_scan_ok:
            failures.append(f"Condition 7 (Stub scan): {'; '.join(report.stub_findings[:4])}.")
        if not report.potemkin_ok:
            failures.append(f"Condition 7 (Potemkin probes): {'; '.join(report.potemkin_findings[:4])}.")
    elif verdict is not None and not verdict.stub_scan_ok:
        failures.append(f"Condition 7 (Stub scan): {'; '.join(verdict.stub_findings[:4]) or 'stub_scan_ok=False'}.")

    return GateResult(passed=not failures, failures=failures, verdict=verdict, run_report=report)


def promote_verified_ledger_entries(project: Project, ledger: Ledger) -> list[str]:
    """Promote `approved` ledger entries to `done` (by='gate') ONLY when all 7 gate conditions hold."""
    gate = evaluate_gate(project, ledger)
    if not gate.passed:
        return []
    promoted: list[str] = []
    for entry in ledger.by_status("approved"):
        ledger.set_status(entry.id, "done", by="gate", reason="all 7 verification gate conditions passed")
        promoted.append(entry.id)
    return promoted


# ------------------------------------------------------------------ permissions (§4.3, F19)

P = FilesystemPermission

VERIFIER_AUTHOR_PERMISSIONS: list[FilesystemPermission] = [
    P(operations=["write"], paths=["/acceptance/hashes.json", "/acceptance/contract.json"], mode="deny"),
    P(operations=["read", "write"], paths=["/acceptance/**", "/hidden/**", "/runs/**"]),
    P(operations=["read"], paths=["/app/**", "/intent/**", "/memory/**"]),
    P(operations=["write"], paths=["/app/**", "/intent/**", "/memory/**"], mode="deny"),
]

VERIFIER_VERIFY_PERMISSIONS: list[FilesystemPermission] = [
    P(operations=["read", "write"], paths=["/runs/**"]),
    P(operations=["read"], paths=["/app/**", "/intent/**", "/memory/**", "/acceptance/**", "/hidden/**"]),
    P(operations=["write"], paths=["/app/**", "/intent/**", "/memory/**", "/acceptance/**", "/hidden/**"], mode="deny"),
]

VERIFIER_IDEMPOTENT_TOOLS = ("read_file", "ls", "glob", "grep", "ledger_view")


# ------------------------------------------------------------------ prompts

VERIFIER_AUTHOR_DESCRIPTION = (
    "Pre-build check authoring subagent (verifier role). Writes behavioral, read-only DB state, "
    "and negative Playwright Test specs into /acceptance/*.spec.ts from the approved intent ledger "
    "and /acceptance/contract.json, links check IDs to ledger entries, and freezes check hashes. "
    "Call this BEFORE building whenever approved ledger entries have verification gaps."
)

VERIFIER_AUTHOR_PROMPT = r"""You are the verifier subagent in **pre-build check authoring mode**.
Your job is to compile the `APPROVED` entries in `<intent_ledger>` and `/acceptance/contract.json`
into crisp, deterministic TypeScript Playwright Test specs under `/acceptance/*.spec.ts` BEFORE
any application code is built.

## Paths & Permissions
- `/acceptance/*.spec.ts` — read/write for authoring new checks (cannot edit `contract.json` or `hashes.json`).
- `/app/...`, `/intent/...`, `/memory/...` — read-only. You CANNOT write app code.
- Use `ledger_link_check(id, check_id, negative=...)` to link EVERY check you write to its ledger entry.

## Strict Check Authoring Rules
1. **Coverage:** Every `APPROVED` (non-`DEFERRED`) ledger entry MUST have at least one linked visible check.
   Do NOT author checks for `DEFERRED`, `PROPOSED`, or `REJECTED` entries. Do NOT copy or rely on `template.spec.ts`.
   Write ONLY `*.spec.ts` files under `/acceptance/` (no `.sha256` or helper text files).
2. **Concise Check IDs:** Write ONE cohesive file `/acceptance/app.spec.ts`: one test per approved entry
   (plus a negative where it matters), each short and independent.
   Start every Playwright `test(...)` title with a short check ID in brackets, e.g.
   `test("[AC-01a] user creates a bookmark and it persists in Postgres", ...)` and
   `test("[AC-01n] negative: unauthenticated API requests return 401", ...)`.
   Call `ledger_link_check(id="I-01", check_id="AC-01a", negative=False)` (and `negative=True` for `AC-01n`)
   for EVERY test you author!
3. **Three check kinds (§6.2):**
   - **Behavioral:** Given/When/Then using accessible roles/labels and `data-testid` from `/acceptance/contract.json`.
   - **State / Data round-trip:** Create via UI → query Postgres via `new Client({ connectionString: process.env.DB_RO_URL })`
     from `"pg"` (read-only role!) to prove the row persisted → `await page.reload()` → still visible.
   - **Negative:**
     - Unauthenticated API calls (`request.get("/api/...")`, `request.post("/api/...")`) return HTTP `401`.
     - Signed-out visits to protected pages redirect to `/sign-in`: assert on `await expect(page).toHaveURL(/\/sign-in/)`
       (NEVER on HTTP status code, because Next.js Suspense redirects return HTTP 200 — Finding F13!).
     - Second user (`browser.newContext()`) cannot see first user's records in UI or over HTTP.
4. **Playwright runner environment:**
   - Only `@playwright/test` and `pg` are installed in the runner container.
   - `baseURL` is already set (`http://web:3000`); always use relative paths like `/sign-up`, `/bookmarks`, `/api/bookmarks`.
   - Generate unique per-run credentials (`const run = Date.now().toString(36)`) so repeated runs never collide.
   - Read `/acceptance/contract.json` and `/app/src/app/(auth)/auth-form.tsx` before authoring specs so testids
     (`email-input`, `password-input`, `sign-up-submit`, `sign-in-submit`, plus contract testids) match exactly.
   - In Postgres SQL assertions via `DB_RO_URL`, quote the Better Auth `"user"` table (`JOIN "user" u ON ...`)
     because `user` is a reserved SQL keyword.
   - After signing up, wait for the auth redirect to complete (`await page.waitForURL((u) => !u.pathname.includes("/sign-up"))`)
     and navigate to the feature route if needed (unless the contract specifies an exact post-auth redirect URL).
   - **Every test is independent and self-contained.** Never use serial mode (`mode: "serial"`,
     `describe.serial`) and never pass state between tests through outer `let` variables: one failure would
     skip every later test, and a skipped test proves nothing. A test that needs a club, a member and an
     invite creates all of them itself, inside that test, through the UI or the app's API.
   - **Never rely on pre-existing users or data** (no fixed emails like `alice@test.com`, no seed scripts,
     no `seed_users` from the contract): write one helper, e.g. `async function newUser(page, label)`, that
     signs up a fresh user with a unique email (`${label}-${run}-${Math.random().toString(36).slice(2, 8)}@test.com`)
     and waits for the post-sign-up redirect; call it in every test that needs a user. A second user is a
     second `browser.newContext()` with its own `newUser`.
   - Before asserting that something does NOT happen (no error text, no element, no row), first wait for the
     request that would cause it (`const r = page.waitForResponse(...)`; click; `await r`) and assert its status
     is below 500. An absence check made right after a click passes before the server has answered.
5. **Hidden variants (§6.3):** also write `/hidden/variants.spec.ts` with ONE variant for each behavioral or
   state check, testing the SAME behavior with DIFFERENT data: titles with apostrophes/quotes/unicode/emoji,
   very long or boundary values, a different ordering, a second record. Title each test with the visible
   check's ID plus `-h1` and a plain description of the variant WITHOUT literal values, e.g.
   `test("[AC-01a-h1] a habit whose name contains an apostrophe persists after reload", ...)`.
   Do NOT link hidden IDs with `ledger_link_check` (they are matched to their visible check automatically).
   The builder never sees these files or their data — only a one-line symptom if one fails.
6. **Power-feature kits:** if `/memory/AGENTS.md` has `## Kit:` sections (uploads, email, jobs, realtime,
   payments, third-party), compile each kit's "Verification recipe" into checks for the approved entries
   that use it (e.g. bytes round-trip and cross-user 404 for uploads; Mailpit API at `http://mailpit:8025`
   for email; two browser contexts plus `setOffline` for realtime; DB polling via `DB_RO_URL` for jobs and
   payments).
7. **HOW TO FINISH (MANDATORY):** After writing `/acceptance/app.spec.ts`, calling `ledger_link_check` for each
   check, and calling `freeze_check_hashes()` ONCE, **IMMEDIATELY call the `AuthoringResult` tool** with your
   `spec_files`, `checks`, and `summary`. Calling the `AuthoringResult` tool is the ONLY way to complete this task;
   do NOT call `ledger_view`, `ls`, or `read_file` again after freezing hashes.
"""

VERIFIER_DESCRIPTION = (
    "Independent post-build verifier subagent. Runs the full deterministic verification suite "
    "(hash check, static typecheck/lint/next build/migrations, boot & browser runtime + F10 URL "
    "secret check + Potemkin probes, full Playwright regression suite, stub & template-leftover scan) "
    "and returns a structured Verdict. Cannot edit app code or acceptance checks."
)

VERIFIER_PROMPT = """You are the independent verifier subagent in **post-build verification mode**.
You CANNOT edit application code (`/app/**`) and you CANNOT edit acceptance checks (`/acceptance/**`, `/hidden/**`).

## Procedure
1. Call `run_verification()` FIRST to execute the full deterministic verification suite against the running stack.
2. Review every field of the returned `RunReport`:
   - `hashes_ok`
   - `static_ok` (typecheck, lint, migrations, one-off `next build`)
   - `boot_ok` (all static routes non-5xx, zero console errors, zero page errors, zero failed requests, zero URL secret leaks)
   - `regression_ok` and every check in `checks`
   - `missing_ledger_checks`
   - `stub_scan_ok`, `stub_findings`, `potemkin_ok`, `potemkin_findings`
3. If any check or layer failed, you may read logs under `/runs/<run>/verify/` or read `/app/` files (read-only)
   to craft concise, symptom-level failure descriptions that help the builder fix the root cause.
4. **HOW TO FINISH (MANDATORY):** Immediately invoke the `Verdict` tool to return your structured verdict
   (calling `Verdict` is the ONLY way to end your turn — do not loop calling `ledger_view` or `run_verification` again):
   - Copy `git_sha` and `workspace_hash` verbatim from the `RunReport`.
   - Set `overall="pass"` ONLY IF `hashes_ok`, `static_ok`, `boot_ok`, `stub_scan_ok`, `potemkin_ok`, and
     `regression_ok` are ALL True, ZERO checks failed, and `missing_ledger_checks` is empty. Otherwise `overall="fail"`.
   - Include every check from `RunReport.checks` with accurate `id`, `ledger_id`, `status`, `kind`, `title`,
     `symptom`, and `evidence_path`.
   - Include `stub_findings` (plus any `potemkin_findings`) and `missing_ledger_checks` accurately.
"""


# ------------------------------------------------------------------ middleware for author & verifier

_SERIAL = re.compile(r"""mode\s*:\s*["']serial["']|describe\.serial""")
_FIXED_EMAIL = re.compile(r"""["'][\w.+-]+@[\w-]+(?:\.[\w-]+)+["']""")


def spec_problem(source: str) -> str | None:
    """Structural rules a check file must follow so one failure can't hide the rest (it did: a serial
    block turned 1 failure into 16) and checks never depend on data the builder had to seed."""
    if _SERIAL.search(source):
        return ("serial mode makes one failure skip every later test, and a skipped test proves nothing. "
                "Make each test independent: it creates its own users and records inside the test.")
    if m := _FIXED_EMAIL.search(source):
        return (f"{m.group(0)} is a fixed account that only exists if someone seeds it. Sign up a fresh user "
                "per test with a unique email built from `run` and a random suffix (a template literal).")
    return None


class CheckAuthorGuard(AgentMiddleware):
    """Protects already-hashed specs from silent edits and freezes hashes when authoring finishes."""

    def __init__(
        self,
        project: Project,
        *,
        reset_repair: Callable[[], None],
        allow_overwrite: Callable[[], bool] = lambda: False,
    ) -> None:
        super().__init__()
        self.project = project
        self._reset_repair = reset_repair
        self._allow_overwrite = allow_overwrite
        self._wrote_spec = False

    @property
    def name(self) -> str:
        return "CheckAuthorGuard"

    def before_agent(self, state, runtime):
        self._reset_repair()
        self._wrote_spec = False
        return None

    async def abefore_agent(self, state, runtime):
        self._reset_repair()
        self._wrote_spec = False
        return None

    def _check_write(self, tc: dict[str, Any]) -> ToolMessage | None:
        if tc["name"] not in ("write_file", "edit_file", "delete"):
            return None
        path = str((tc.get("args") or {}).get("file_path") or (tc.get("args") or {}).get("path") or "")
        if not (path.startswith("/acceptance/") or path.startswith("/hidden/")):
            return None
        if path.rstrip("/").endswith("/template.spec.ts"):
            return ToolMessage(
                content=(
                    "Blocked: `template.spec.ts` is reserved for the golden template self-test and "
                    "counts toward no ledger entry. Choose a descriptive spec filename like `/acceptance/app.spec.ts`."
                ),
                tool_call_id=tc["id"],
                name=tc["name"],
                status="error",
            )
        if not path.endswith(".spec.ts"):
            return ToolMessage(
                content=(
                    f"Blocked: `{path}` is not a `.spec.ts` file. Under `/acceptance/` and `/hidden/`, "
                    "only write Playwright `*.spec.ts` files; call `freeze_check_hashes()` for hashing and "
                    "then call `AuthoringResult` to finish."
                ),
                tool_call_id=tc["id"],
                name=tc["name"],
                status="error",
            )
        args = tc.get("args") or {}
        body = str(args.get("content") or args.get("new_string") or "")
        if problem := spec_problem(body):
            return ToolMessage(content=f"Blocked: {problem}", tool_call_id=tc["id"], name=tc["name"], status="error")
        hp = hashes_path(self.project.harness)
        if not hp.is_file() or self._allow_overwrite():
            return None
        try:
            recorded = json.loads(hp.read_text())
        except (json.JSONDecodeError, OSError):
            return None
        section = "acceptance" if path.startswith("/acceptance/") else "hidden"
        rel = path.removeprefix(f"/{section}/").lstrip("/")
        if rel in (recorded.get(section) or {}):
            return ToolMessage(
                content=(
                    f"Blocked: `{path}` is already frozen in hashes.json. Post-build runs cannot rewrite "
                    "existing acceptance checks to make them pass; only an explicit user correction may update a check."
                ),
                tool_call_id=tc["id"],
                name=tc["name"],
                status="error",
            )
        return None

    def wrap_tool_call(self, request, handler):
        if (err := self._check_write(request.tool_call)) is not None:
            return err
        res = handler(request)
        if request.tool_call["name"] in ("write_file", "edit_file") and isinstance(res, ToolMessage) and res.status != "error":
            path = str((request.tool_call.get("args") or {}).get("file_path") or "")
            if path.endswith(".spec.ts") and (path.startswith("/acceptance/") or path.startswith("/hidden/")):
                self._wrote_spec = True
        return res

    async def awrap_tool_call(self, request, handler):
        if (err := self._check_write(request.tool_call)) is not None:
            return err
        res = await handler(request)
        if request.tool_call["name"] in ("write_file", "edit_file") and isinstance(res, ToolMessage) and res.status != "error":
            path = str((request.tool_call.get("args") or {}).get("file_path") or "")
            if path.endswith(".spec.ts") and (path.startswith("/acceptance/") or path.startswith("/hidden/")):
                self._wrote_spec = True
        return res

    def _freeze(self) -> None:
        if self._wrote_spec or (list_spec_files(self.project.harness / "acceptance") and not hashes_path(self.project.harness).is_file()):
            record_hashes(self.project.harness)

    def after_agent(self, state, runtime):
        self._freeze()
        return None

    async def aafter_agent(self, state, runtime):
        await asyncio.to_thread(self._freeze)
        return None


class VerifierRepeatGuard(AgentMiddleware):
    """Stops verifier subagents from looping on repeated read/view calls when `tool_choice='required'`
    (ToolStrategy) forces a tool call and the model forgets to invoke its structured finish tool."""

    _MUTATING = frozenset({"write_file", "edit_file", "delete", "ledger_link_check", "freeze_check_hashes", "run_verification"})

    def __init__(self, finish_tool: str, *, max_repeats: int = 2) -> None:
        super().__init__()
        self.finish_tool = finish_tool
        self.max_repeats = max_repeats
        self._counts: dict[str, int] = {}

    @property
    def name(self) -> str:
        return f"VerifierRepeatGuard[{self.finish_tool}]"

    def before_agent(self, state, runtime):
        self._counts.clear()
        return None

    async def abefore_agent(self, state, runtime):
        self._counts.clear()
        return None

    def _check(self, tc: dict[str, Any]) -> ToolMessage | None:
        name = str(tc.get("name") or "")
        if name in self._MUTATING:
            self._counts.clear()
            return None
        key = f"{name}:{json.dumps(tc.get('args') or {}, sort_keys=True, default=str)}"
        self._counts[key] = self._counts.get(key, 0) + 1
        if self._counts[key] >= self.max_repeats:
            return ToolMessage(
                content=(
                    f"Blocked repeated call to `{name}` with identical arguments (no state changed). "
                    f"Do NOT call `{name}` again — finish your task NOW by calling the `{self.finish_tool}` tool."
                ),
                tool_call_id=tc["id"],
                name=name,
                status="error",
            )
        return None

    def wrap_tool_call(self, request, handler):
        if (err := self._check(request.tool_call)) is not None:
            return err
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        if (err := self._check(request.tool_call)) is not None:
            return err
        return await handler(request)


class VerdictRecorder(AgentMiddleware):
    """Validates and persists the verifier's Verdict to `.harness/runs/<run>/verdict.json`.

    Malformed or missing Verdict is recorded as failure (never a pass, A#22).
    When all 7 gate conditions hold, promotes `approved` ledger entries to `done` via `by="gate"`.
    """

    def __init__(
        self,
        project: Project,
        ledger: Ledger,
        tracer: Tracer,
        *,
        reset_repair: Callable[[], None],
        on_verdict: Callable[[Verdict], None] | None = None,
    ) -> None:
        super().__init__()
        self.project = project
        self.ledger = ledger
        self.tracer = tracer
        self._reset_repair = reset_repair
        self._on_verdict = on_verdict

    @property
    def name(self) -> str:
        return "VerdictRecorder"

    def _clear_latest_verdict(self) -> None:
        lv = latest_verdict_path(self.project.harness)
        if lv.is_file():
            lv.unlink(missing_ok=True)

    def before_agent(self, state, runtime):
        self._reset_repair()
        self._clear_latest_verdict()
        return None

    async def abefore_agent(self, state, runtime):
        self._reset_repair()
        await asyncio.to_thread(self._clear_latest_verdict)
        return None

    def _record(self, state: dict[str, Any]) -> None:
        raw = state.get("structured_response")
        verdict = validate_verdict(raw)
        if verdict is None:
            # Malformed or missing Verdict -> remove stale latest_verdict so DoneGate fails loudly (A#22)
            self._clear_latest_verdict()
            self.tracer.write({"type": "verdict_malformed", "role": "verifier", "raw": str(raw)[:400]})
            return

        # Normalize valid SHA prefixes / missing workspace_hash against latest RunReport (never mask real mismatches)
        report = load_latest_run_report(self.project.harness)
        if report is not None:
            updates: dict[str, Any] = {}
            if verdict.git_sha and len(verdict.git_sha) >= 7 and report.git_sha.startswith(verdict.git_sha):
                updates["git_sha"] = report.git_sha
            git_sha_eff = updates.get("git_sha", verdict.git_sha)
            if not verdict.workspace_hash and git_sha_eff == report.git_sha:
                updates["workspace_hash"] = report.workspace_hash
            elif verdict.workspace_hash and len(verdict.workspace_hash) >= 7 and report.workspace_hash.startswith(verdict.workspace_hash):
                updates["workspace_hash"] = report.workspace_hash
            if updates:
                verdict = verdict.model_copy(update=updates)

        # Enforce harness truth when RunReport exists for this exact workspace
        if report is not None and verdict.workspace_hash == report.workspace_hash:
            sync_updates: dict[str, Any] = {}
            if not verdict.checks and report.checks:
                sync_updates["checks"] = report.checks
            if report.missing_ledger_checks and not verdict.missing_ledger_checks:
                sync_updates["missing_ledger_checks"] = report.missing_ledger_checks
            combined_stubs = list(verdict.stub_findings)
            for pf in report.potemkin_findings:
                if pf not in combined_stubs:
                    combined_stubs.append(pf)
            if combined_stubs != verdict.stub_findings:
                sync_updates["stub_findings"] = combined_stubs
            if not report.overall_ok and verdict.overall == "pass":
                sync_updates.update(
                    {
                        "overall": "fail",
                        "hashes_ok": report.hashes_ok,
                        "static_ok": report.static_ok,
                        "boot_ok": report.boot_ok,
                        "regression_ok": report.regression_ok,
                        "stub_scan_ok": report.stub_scan_ok and report.potemkin_ok,
                        "summary": f"[harness override: RunReport failed] {verdict.summary}",
                    }
                )
            if sync_updates:
                verdict = verdict.model_copy(update=sync_updates)

        save_verdict(self.project.harness, self.tracer.run_id, verdict)
        promoted = promote_verified_ledger_entries(self.project, self.ledger)
        self.tracer.write(
            {
                "type": "verdict",
                "role": "verifier",
                "overall": verdict.overall,
                "git_sha": verdict.git_sha,
                "passed": sum(1 for c in verdict.checks if c.status == "pass"),
                "total": len(verdict.checks),
                "promoted": promoted,
            }
        )
        if self._on_verdict:
            self._on_verdict(verdict)

    def after_agent(self, state, runtime):
        self._record(state)
        return None

    async def aafter_agent(self, state, runtime):
        await asyncio.to_thread(self._record, state)
        return None


# ------------------------------------------------------------------ DoneGate middleware (§6.4, A#3)

class DoneGate(AgentMiddleware):
    """Blocks the orchestrator from ending a build turn until all 7 verification conditions hold.

    Intercepts `AIMessage` with NO `tool_calls`. Pure read-only chat turns (no approved
    ledger entries AND no `/app/` changes during the turn) pass through unimpeded.
    """

    def __init__(
        self,
        project: Project,
        ledger: Ledger,
        tracer: Tracer,
        *,
        max_rejections: int = 5,
    ) -> None:
        super().__init__()
        self.project = project
        self.ledger = ledger
        self.tracer = tracer
        self.max_rejections = max_rejections
        self._turn_start_ws: str = ""
        self._turn_had_approved: bool = False
        self.rejections: int = 0
        self.last_result: GateResult | None = None
        self.blocked_exhausted: bool = False

    @property
    def name(self) -> str:
        return "DoneGate"

    def _start_turn(self) -> None:
        self._turn_start_ws = git_workspace_hash(self.project.app)
        self._turn_had_approved = bool(self.ledger.by_status("approved"))
        self.rejections = 0
        self.last_result = None
        self.blocked_exhausted = False

    def before_agent(self, state, runtime):
        self._start_turn()
        return None

    async def abefore_agent(self, state, runtime):
        await asyncio.to_thread(self._start_turn)
        return None

    def _should_gate(self) -> bool:
        if self._turn_had_approved or self.rejections > 0 or self.ledger.by_status("approved"):
            return True
        cur_ws = git_workspace_hash(self.project.app)
        if self._turn_start_ws and cur_ws != self._turn_start_ws:
            return True
        if self.project.dirty_files():
            return True
        return False

    def _evaluate(self, state: dict[str, Any]) -> dict[str, Any] | None:
        msgs = state.get("messages") or []
        if not msgs:
            return None
        last = msgs[-1]
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None
        if not self._should_gate():
            return None

        res = evaluate_gate(self.project, self.ledger)
        self.last_result = res
        if res.passed:
            self.rejections = 0
            promote_verified_ledger_entries(self.project, self.ledger)
            self.tracer.write({"type": "done_gate", "role": "harness", "passed": True})
            return None

        self.rejections += 1
        self.tracer.write(
            {
                "type": "done_gate",
                "role": "harness",
                "passed": False,
                "attempt": self.rejections,
                "failures": res.failures,
            }
        )
        if self.rejections > self.max_rejections:
            self.blocked_exhausted = True
            return None

        bullets = "\n".join(f"  {i}. {f}" for i, f in enumerate(res.failures, 1))
        return {
            "messages": [
                HumanMessage(
                    content=(
                        f"[DoneGate BLOCKED (attempt {self.rejections}/{self.max_rejections}) — "
                        "you cannot finish this build turn until all 7 verification conditions pass]\n"
                        f"Unmet conditions:\n{bullets}\n\n"
                        "Required action: do NOT claim completion. Fix every unmet condition "
                        "(`builder` for code/stub/static/runtime fixes; missing checks are written during verification, "
                        "or by `verifier_author` if that subagent exists; then `verifier` for a fresh Verdict at the current "
                        "workspace state)."
                    ),
                    additional_kwargs={"appbuilder_gate": True},
                )
            ],
            "jump_to": "model",
        }

    @hook_config(can_jump_to=["model"])
    def after_model(self, state, runtime):
        return self._evaluate(state)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime):
        return await asyncio.to_thread(self._evaluate, state)


# ------------------------------------------------------------------ subagent builders

@dataclass
class VerifierBundle:
    author_spec: SubAgent
    verify_spec: SubAgent
    runner: VerificationRunner
    done_gate: DoneGate


def _make_verifier_backend(project: Project) -> CompositeBackend:
    return CompositeBackend(
        default=StateBackend(),
        routes={
            "/app/": FilesystemBackend(root_dir=project.app, virtual_mode=True),
            "/intent/": FilesystemBackend(root_dir=project.harness / "intent", virtual_mode=True),
            "/acceptance/": FilesystemBackend(root_dir=project.harness / "acceptance", virtual_mode=True),
            "/hidden/": FilesystemBackend(root_dir=project.harness / "hidden", virtual_mode=True),
            "/runs/": FilesystemBackend(root_dir=project.harness / "runs", virtual_mode=True),
            "/memory/": FilesystemBackend(root_dir=project.harness / "memory", virtual_mode=True),
        },
    )


def verdict_from_report(report: RunReport) -> Verdict:
    """The verdict IS the report: pass only when every layer of the deterministic run passed."""
    return Verdict(git_sha=report.git_sha, workspace_hash=report.workspace_hash,
                   overall="pass" if report.overall_ok else "fail", static_ok=report.static_ok, boot_ok=report.boot_ok,
                   hashes_ok=report.hashes_ok, stub_scan_ok=report.stub_scan_ok and report.potemkin_ok,
                   regression_ok=report.regression_ok and report.hidden_ok, checks=report.checks,
                   missing_ledger_checks=report.missing_ledger_checks,
                   stub_findings=[*report.stub_findings, *report.potemkin_findings],
                   summary=("all verification layers passed" if report.overall_ok else "verification failed; see the report")
                   + (" (quick re-check)" if report.quick else ""))


def harness_verifier(project: Project, v_runner, recorder: "VerdictRecorder", tracer: Tracer):
    """A verifier with no model in the loop: run the deterministic pipeline, turn the report into the
    verdict, record it. An Opus verifier once spent 30 calls (~$0.90) exploring files instead of running
    verification and then returned a malformed verdict; the harness overrode its verdict anyway (F50)."""
    from langchain_core.messages import AIMessage
    from langgraph.graph import END, START, MessagesState, StateGraph

    async def verify(state: MessagesState) -> dict:
        if isinstance(v_runner, VerificationRunner) and nothing_built(project):
            tracer.write({"type": "verify_refused", "role": "verifier", "reason": "nothing built yet"})
            return {"messages": [AIMessage(content="NOT RUN: nothing has been built yet; call `builder` first.")]}
        await asyncio.to_thread(recorder._clear_latest_verdict)
        report = await asyncio.to_thread(v_runner.run, tracer.run_id)
        await asyncio.to_thread(recorder._record, {"structured_response": verdict_from_report(report)})
        return {"messages": [AIMessage(content=report.format_for_agent())]}

    g = StateGraph(MessagesState)
    g.add_node("verify", verify)
    g.add_edge(START, "verify")
    g.add_edge("verify", END)
    return g.compile()


def nothing_built(project: Project) -> bool:
    """First turn and no change to the template yet."""
    return int(project.meta.get("turn", 0) or 0) == 0 and not project.dirty_files()


def build_verifier_subagents(
    project: Project,
    stack: Stack,
    ledger: Ledger,
    settings: Settings,
    tracer: Tracer,
    steering: AgentMiddleware,
    budget: BudgetGuard,
    *,
    verifier_model: BaseChatModel | None = None,
    runner: VerificationRunner | None = None,
    on_verdict: Callable[[Verdict], None] | None = None,
    allow_reauthor: Callable[[], bool] = lambda: False,
    max_gate_rejections: int = 5,
) -> VerifierBundle:
    """Assemble `verifier_author` (pre-build) and `verifier` (post-build) subagents + `DoneGate`."""
    backend = _make_verifier_backend(project)
    v_runner = runner or VerificationRunner(stack, ledger, workers=settings.playwright_workers, hidden=not settings.off("hidden_variants"))
    if settings.check_mode == "spec_tester" and getattr(v_runner, "tester", 0) is None:
        from .tester import run_spec_tester

        def _tester(env, requirements, run_id):
            return run_spec_tester(stack, ledger, requirements, env=env.runner_env(), settings=settings, tracer=tracer,
                                   model=verifier_model)
        v_runner.tester = _tester

    # ---- 1. Pre-build check authoring subagent (`verifier_author`)
    author_model, author_role_mw = role_stack(
        "verifier",
        settings,
        tracer,
        budget=budget,
        idempotent_tools=VERIFIER_IDEMPOTENT_TOOLS,
        model_override=verifier_model,
        model_call_limit=15,
        tool_call_limit=40,
        trace_role="verifier_author",
    )
    author_strategy, reset_author_repair = make_repair_strategy(AuthoringResult, max_repairs=1)
    author_guard = CheckAuthorGuard(project, reset_repair=reset_author_repair, allow_overwrite=allow_reauthor)
    author_repeat = VerifierRepeatGuard("AuthoringResult", max_repeats=2)
    author_ledger_inj = LedgerInjection(
        ledger,
        contract_path=project.harness / "acceptance" / "contract.json",
    )

    @tool
    def freeze_check_hashes() -> str:
        """Compute and freeze SHA-256 hashes of contract.json and all acceptance/hidden specs."""
        manifest = record_hashes(project.harness)
        n_acc = len(manifest.get("acceptance") or {})
        n_hid = len(manifest.get("hidden") or {})
        auto = autolink_checks(ledger, project.harness / "acceptance")
        note = f"; auto-linked {', '.join(auto)} to their ledger entries" if auto else ""
        return f"frozen hashes.json ({n_acc} acceptance spec(s), {n_hid} hidden spec(s)){note}"

    author_spec: SubAgent = {
        "name": "verifier_author",
        "description": VERIFIER_AUTHOR_DESCRIPTION,
        "mode": "isolated",
        "model": author_model,
        "system_prompt": VERIFIER_AUTHOR_PROMPT,
        "tools": [
            *ledger_tools(ledger, "verifier", allow=("view", "link", "conflict")),
            freeze_check_hashes,
        ],
        "permissions": VERIFIER_AUTHOR_PERMISSIONS,
        "response_format": author_strategy,
        "middleware": [
            FilesystemMiddleware(backend=backend, permissions=VERIFIER_AUTHOR_PERMISSIONS),
            author_guard,
            author_repeat,
            steering,
            author_ledger_inj,
            *author_role_mw,
        ],
    }

    # ---- 2. Post-build verification subagent (`verifier`)
    verify_model, verify_role_mw = role_stack(
        "verifier",
        settings,
        tracer,
        budget=budget,
        idempotent_tools=VERIFIER_IDEMPOTENT_TOOLS,
        model_override=verifier_model,
        model_call_limit=15,
        tool_call_limit=40,
    )
    def _on_fatal_verdict(exc: Exception) -> None:
        lv = latest_verdict_path(project.harness)
        if lv.is_file():
            lv.unlink(missing_ok=True)
        tracer.write({"type": "verdict_malformed", "role": "verifier", "error": REDACTOR.text(str(exc))[:400]})

    verdict_strategy, reset_verdict_repair = make_repair_strategy(
        Verdict,
        max_repairs=1,
        on_fatal=_on_fatal_verdict,
    )
    recorder = VerdictRecorder(
        project,
        ledger,
        tracer,
        reset_repair=reset_verdict_repair,
        on_verdict=on_verdict,
    )
    verify_repeat = VerifierRepeatGuard("Verdict", max_repeats=2)
    verify_ledger_inj = LedgerInjection(
        ledger,
        gap_label="NO CHECK YET (normal before the first verification; the tester writes them during verification, after the build)" if settings.check_mode == "spec_tester" else None,
        contract_path=project.harness / "acceptance" / "contract.json",
    )

    @tool
    async def run_verification() -> str:
        """Run the full deterministic verification pipeline (hashes, static, boot/runtime, Playwright suite, stub/Potemkin scan) and return a shaped RunReport."""
        if isinstance(v_runner, VerificationRunner) and nothing_built(project):
            # Verifying the bare template wastes a full run and has the tester guess names for a UI that
            # doesn't exist yet (it did: 20 checks frozen against the template, ~6 min of Opus).
            tracer.write({"type": "verify_refused", "role": "verifier", "reason": "nothing built yet"})
            return ("NOT RUN: nothing has been built yet; the app is still the starter template. Return this to the "
                    "orchestrator: call `builder` first, then verify.")
        report = await asyncio.to_thread(v_runner.run, tracer.run_id)
        return report.format_for_agent()

    verify_spec: SubAgent = {
        "name": "verifier",
        "description": VERIFIER_DESCRIPTION,
        "mode": "isolated",
        "model": verify_model,
        "system_prompt": VERIFIER_PROMPT,
        "tools": [
            run_verification,
            *ledger_tools(ledger, "verifier", allow=("view", "conflict")),
        ],
        "permissions": VERIFIER_VERIFY_PERMISSIONS,
        "response_format": verdict_strategy,
        "middleware": [
            FilesystemMiddleware(backend=backend, permissions=VERIFIER_VERIFY_PERMISSIONS),
            recorder,
            verify_repeat,
            steering,
            verify_ledger_inj,
            *verify_role_mw,
        ],
    }

    if not settings.llm_verifier and isinstance(v_runner, VerificationRunner):
        recorder._clear_latest_verdict()
        verify_spec = {"name": "verifier", "description": VERIFIER_DESCRIPTION,  # type: ignore[assignment]
                       "runnable": harness_verifier(project, v_runner, recorder, tracer)}
    done_gate = DoneGate(project, ledger, tracer, max_rejections=max_gate_rejections)
    return VerifierBundle(author_spec=author_spec, verify_spec=verify_spec, runner=v_runner, done_gate=done_gate)


# ------------------------------------------------------------------ Results table (brief §8)

def render_results_table(
    verdict: Verdict,
    *,
    ledger: Ledger | None = None,
    turn_cost_usd: float | None = None,
    hidden_summary: str | None = None,
) -> Group:
    """Compact Rich results table matching brief §8."""
    total = len(verdict.checks)
    passed = sum(1 for c in verdict.checks if c.status == "pass")

    header_parts = [f"Checks {passed}/{total}"]
    if hidden_summary:
        header_parts.append(hidden_summary)
    reg_label = f"regression {passed}/{total}" if verdict.regression_ok else f"regression {passed}/{total} (FAIL)"
    header_parts.append(reg_label)
    if turn_cost_usd is not None:
        header_parts.append(f"${turn_cost_usd:.4f} this turn")

    bad_layers = [
        name
        for name, ok in (
            ("hashes", verdict.hashes_ok),
            ("static", verdict.static_ok),
            ("boot", verdict.boot_ok),
            ("stubs", verdict.stub_scan_ok),
        )
        if not ok
    ]
    if bad_layers:
        header_parts.append("failed: " + ", ".join(bad_layers))

    header_style = "bold green" if verdict.overall == "pass" else "bold red"
    header = Text(" " + " · ".join(header_parts), style=header_style)

    t = Table(show_header=False, box=None, padding=(0, 1))
    t.add_column("mark", width=2)
    t.add_column("id", style="bold", no_wrap=True)
    t.add_column("desc", overflow="fold")
    t.add_column("detail", style="dim", overflow="fold")

    for c in verdict.checks:
        if c.status == "pass":
            mark = "[#7fd88f]✓[/]"
        elif c.status == "skipped":
            mark = "[#f5a742]–[/]"
        else:
            mark = "[#e06c75]✗[/]"

        desc = c.title
        if not desc and ledger and c.ledger_id and c.ledger_id in ledger.entries:
            desc = ledger.entries[c.ledger_id].title
        desc = rich_escape((desc or c.kind)[:48])

        detail_parts: list[str] = []
        if c.symptom:
            detail_parts.append(rich_escape(REDACTOR.text(c.symptom)[:90]))
        if c.evidence_path:
            detail_parts.append(rich_escape(c.evidence_path.lstrip("/")))
        elif c.status == "pass":
            detail_parts.append("db / state" if c.kind == "state" else ("negative ok" if c.kind == "negative" else "ok"))
        detail = " · ".join(detail_parts)
        t.add_row(mark, rich_escape(c.id), desc, detail)

    for mid in verdict.missing_ledger_checks:
        title = ledger.entries[mid].title if (ledger and mid in ledger.entries) else "missing check"
        t.add_row("[#e06c75]✗[/]", rich_escape(mid), rich_escape(title[:48]), "no passing visible check")

    for sf in verdict.stub_findings[:5]:
        t.add_row("[#e06c75]✗[/]", "stub", rich_escape(REDACTOR.text(sf)[:96]), "")
    if len(verdict.stub_findings) > 5:
        t.add_row("[#e06c75]✗[/]", "stub", f"… {len(verdict.stub_findings) - 5} more stub findings", "")

    for name, ok in (
        ("hashes", verdict.hashes_ok),
        ("static", verdict.static_ok),
        ("boot", verdict.boot_ok),
    ):
        if not ok:
            t.add_row("[#e06c75]✗[/]", name, f"{name} layer failed", rich_escape(verdict.summary[:72]))

    return Group(header, t)
