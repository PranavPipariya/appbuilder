"""Phase 4 end-to-end against a real Docker stack and real OpenRouter models:
- orchestrator & builder: deepseek/deepseek-v4-flash
- verifier (pre-build check authoring & post-build verification): anthropic/claude-haiku-5.5

Proves the full Phase 4 verification loop:
  Turn 1:
    1. `verifier_author` authors visible Playwright specs from approved ledger + contract.json
       BEFORE any build code is written, links check IDs via `ledger_link_check`, and harness
       freezes `.harness/acceptance/hashes.json`.
    2. `builder` builds the full-stack Bookmarks app (DB schema + migrations, `/api/bookmarks`,
       `/bookmarks`, `/`, auth redirect, removes template `notes` scaffolding & markers, visibly
       stubs deferred entry).
    3. `verifier` runs the full deterministic suite in `runner` (static: typecheck/lint/migrations/
       one-off `next build`; boot/runtime + F10 URL secret check + Potemkin probes; Playwright e2e
       + read-only `DB_RO_URL` round-trip + negative 401/redirect/cross-user isolation checks;
       stub & template-leftover scan) -> `DoneGate` passes -> approved ledger entries promoted to
       `done` by `gate` -> compact results table renders & `/checks` works.
  Turn 2 (Red check drives a real fix):
    4. Programmatically inject a real authorization regression into `/api/bookmarks/route.ts`
       (breaking unauthenticated 401 rejection).
    5. Run Turn 2: `verifier` catches the RED check (`overall="fail"`), `builder` fixes it
       without modifying frozen checks, `verifier` re-runs full regression suite -> GREEN ->
       `DoneGate` passes -> Turn 2 committed cleanly.

Reports exact model calls, Haiku cache-hit rate (F1), total `$` spent from `cost.jsonl`,
zero OpenRouter key leaks, and zero lingering build containers.

Run: uv run python tests/e2e_phase4.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from rich.console import Console

from appbuilder.checks import list_spec_files, verify_hashes
from appbuilder.config import Profile, Settings
from appbuilder.orchestrator import build_orchestrator
from appbuilder.stack import _run
from appbuilder.ui import Session
from appbuilder.verifier import Verdict, evaluate_gate, load_latest_run_report, load_latest_verdict
from appbuilder.workspace import Project


def _inject_auth_bug(app_dir: Path) -> str:
    """Introduce a realistic bug that still compiles & lints but breaks a Playwright check."""
    api_route = app_dir / "src" / "app" / "api" / "bookmarks" / "route.ts"
    if api_route.is_file():
        src = api_route.read_text()
        if "401" in src:
            # Break unauthenticated 401 check (classic auth regression)
            api_route.write_text(src.replace("401", "200", 1))
            return "replaced first 401 status with 200 in src/app/api/bookmarks/route.ts"
    # Fallback: break home page heading text
    home = app_dir / "src" / "app" / "page.tsx"
    src = home.read_text()
    home.write_text(src.replace("Bookmarks", "BrokenTitle", 1))
    return "replaced 'Bookmarks' heading with 'BrokenTitle' in src/app/page.tsx"


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="ab-e2e4-", dir=Path.home() / "appbuilder-projects"))
    p = Project.create("bookmarks-p4", root=root)
    console = Console(record=True, width=140)
    settings = Settings(budget_cap_usd=0.25)
    sess = Session(p, settings, Profile(kind="developer"), console)
    unexpected_asks: list[str] = []
    all_verdicts: list[tuple[int, Verdict]] = []
    current_turn = {"n": 0}

    async def _no_hang_ask(prompt: str) -> str:
        unexpected_asks.append(prompt)
        print("  [UNEXPECTED INTERRUPT]:", prompt)
        return "n"

    sess.ask = _no_hang_ask  # type: ignore[method-assign]

    orig_on_verdict = sess._on_verdict

    def _track_verdict(v: Verdict) -> None:
        all_verdicts.append((current_turn["n"], v))
        orig_on_verdict(v)

    sess._on_verdict = _track_verdict  # type: ignore[method-assign]

    # Hand-made approved ledger + 1 deferred item (small & concrete to keep spend low)
    i1 = sess.ledger.propose(
        title="Bookmarks CRUD, persistence & auth isolation",
        statement=(
            "Signed-in users at /bookmarks can create a bookmark (title and url) and see it listed, "
            "persisted in Postgres table `bookmark` (columns: id, owner_id, title, url, created_at) "
            "and surviving reload. GET and POST /api/bookmarks are scoped to session owner_id and "
            "return HTTP 401 when unauthenticated. Signed-out visits to /bookmarks redirect to /sign-in. "
            "Another signed-in user cannot see the first user's bookmarks in UI or via GET /api/bookmarks. "
            "Update AuthForm to redirect to /bookmarks after sign-in/sign-up, and remove the template's "
            "example notes scaffolding (src/app/notes/page.tsx, src/app/api/notes/route.ts, "
            "src/server/notes.ts, note table in schema.ts, and TEMPLATE EXAMPLE/PLACEHOLDER comments)."
        ),
        source="stated",
        category="feature",
        reversibility="irreversible",
    )
    sess.ledger.set_status(i1, "approved", by="user")

    i2 = sess.ledger.propose(
        title="Bookmarks home page",
        statement=(
            "The home page (/) displays the heading 'Bookmarks' (data-testid='home-title') "
            "and a link to /bookmarks (data-testid='nav-bookmarks'), with no link to /notes."
        ),
        source="stated",
        category="feature",
    )
    sess.ledger.set_status(i2, "approved", by="user")

    i3 = sess.ledger.propose(
        title="Browser extension import",
        statement="Import bookmarks from a browser extension.",
        source="stated",
        category="feature",
    )
    sess.ledger.set_status(i3, "deferred", by="user", reason="no browser extension yet")

    # Frozen UI & DB contract
    contract = {
        "routes": ["/", "/bookmarks", "/api/bookmarks", "/sign-in", "/sign-up"],
        "post_auth_redirect": "/bookmarks",
        "db_tables": {
            "bookmark": ["id", "owner_id", "title", "url", "created_at"],
        },
        "testids": {
            "/": ["home-title", "nav-bookmarks"],
            "/sign-in": ["email-input", "password-input", "sign-in-submit"],
            "/sign-up": ["email-input", "password-input", "sign-up-submit"],
            "/bookmarks": [
                "signed-in-as",
                "bookmark-title-input",
                "bookmark-url-input",
                "bookmark-submit",
                "bookmarks-list",
                "bookmark-item",
                "bookmarks-empty",
                "deferred-import",
            ],
        },
    }
    (p.harness / "acceptance" / "contract.json").write_text(json.dumps(contract, indent=2))

    results: dict[str, bool] = {}
    t0 = time.time()
    try:
        print("bringing stack up...")
        sess.stack.up(progress=lambda m: print("  ..", m))
        sess.supervisor.start()
        boot0 = await sess.supervisor.gate()
        print("initial boot gate:", boot0.summary().replace("\n", " | "))
        results["initial boot gate passes"] = boot0.ok

        async with AsyncSqliteSaver.from_conn_string(str(p.checkpoint_db)) as cp:
            sess.agent = await build_orchestrator(
                p, sess.stack, sess.supervisor, sess.ledger,
                sess.settings, sess.tracer, sess.steering, sess.budget, sess.profile, cp,
                on_verdict=sess._on_verdict,
                on_done_gate=sess._set_done_gate,
            )

            # ---- Turn 1: Pre-build check authoring -> Build -> Full deterministic verify -> Gate -> Done
            current_turn["n"] = 1
            print("\n=== Turn 1: author checks -> build -> verify ===")
            await sess.run_turn(
                "Build and verify the approved items in the intent ledger now. "
                "First call `verifier_author` to write visible Playwright checks (behavioral, read-only DB_RO_URL "
                "round-trip, and negative 401/redirect/cross-user isolation checks) and freeze hashes. "
                "Then call `builder` to implement the approved entries and remove template notes scaffolding/markers. "
                "Then call `verifier` to run the full deterministic suite; if anything fails, fix via `builder` and re-verify until green."
            )

            acc_specs = list_spec_files(p.harness / "acceptance")
            results["visible acceptance specs authored before/for build (non-template)"] = (
                bool(acc_specs) and all(s.name != "template.spec.ts" for s in acc_specs)
            )
            results["checks linked to both approved ledger entries"] = (
                bool(sess.ledger.entries[i1].checks) and bool(sess.ledger.entries[i2].checks)
            )
            results["hashes.json frozen and verified"] = verify_hashes(p.harness).ok

            t1_report = load_latest_run_report(p.harness)
            t1_verdict = load_latest_verdict(p.harness)
            results["Turn 1 RunReport saved with all layers green"] = (
                t1_report is not None
                and t1_report.hashes_ok
                and t1_report.static_ok
                and t1_report.boot_ok
                and t1_report.regression_ok
                and t1_report.stub_scan_ok
                and t1_report.potemkin_ok
                and not t1_report.missing_ledger_checks
                and bool(t1_report.checks)
            )
            results["Turn 1 Verdict passed and DoneGate passed after commit"] = (
                t1_verdict is not None
                and t1_verdict.overall == "pass"
                and evaluate_gate(p, sess.ledger).passed
            )
            results["approved ledger entries promoted to done by gate (deferred untouched)"] = (
                sess.ledger.entries[i1].status == "done"
                and sess.ledger.entries[i1].history[-1].by == "gate"
                and sess.ledger.entries[i2].status == "done"
                and sess.ledger.entries[i2].history[-1].by == "gate"
                and sess.ledger.entries[i3].status == "deferred"
            )
            results["Turn 1 committed cleanly"] = (
                p.meta["turn"] == 1
                and p.dirty_files() == []
                and p.git("log", "-1", "--pretty=%s").startswith("turn 1:")
            )

            # Check /checks command & toolbar readout
            await sess.command("/checks")
            tb_text = str(sess._toolbar().value)
            results["/checks works and toolbar displays check counts"] = (
                "checks " in tb_text and "Checks " in console.export_text()
            )

            # ---- Turn 2: Inject a real bug -> verifier catches RED -> builder fixes -> verifier turns GREEN
            current_turn["n"] = 2
            bug_desc = _inject_auth_bug(p.app)
            print(f"\n=== Turn 2: injected bug ({bug_desc}) -> verify -> fix -> re-verify ===")
            await sess.run_turn(
                "A regression may have been introduced in the app. Run `verifier` first to identify any failing "
                "checks, then delegate the fix to `builder`, then run `verifier` again until the full suite is green."
            )

            t2_verdicts = [v for turn_n, v in all_verdicts if turn_n == 2]
            results["Turn 2 red check caught by verifier before fix"] = (
                len(t2_verdicts) >= 2 and t2_verdicts[0].overall == "fail"
            )
            results["Turn 2 red check drove real fix and turned green"] = (
                bool(t2_verdicts)
                and t2_verdicts[-1].overall == "pass"
                and verify_hashes(p.harness).ok
                and evaluate_gate(p, sess.ledger).passed
            )
            results["Turn 2 committed cleanly"] = (
                p.meta["turn"] == 2
                and p.dirty_files() == []
                and p.git("log", "-1", "--pretty=%s").startswith("turn 2:")
            )

            # ---- Evidence, metrics, Haiku cache rate, hygiene
            verify_dirs = list((p.harness / "runs").glob("*/verify/run_report.json"))
            results["verification evidence artifacts saved under .harness/runs/<run>/verify/"] = len(verify_dirs) >= 2

            rendered = console.export_text()
            results["compact results table rendered in UI"] = (
                "Checks " in rendered and "regression " in rendered and "✓" in rendered
            )

            ps_out = _run(["docker", "ps", "-a", "--format", "{{.Names}}"], check=False, timeout=30).stdout
            lingering = [n for n in ps_out.splitlines() if f"{sess.stack.name}-build-" in n]
            results["one-off next build containers cleaned up"] = not lingering

            cost_rows = (
                [json.loads(l) for l in (p.harness / "cost.jsonl").read_text().splitlines() if l.strip()]
                if (p.harness / "cost.jsonl").exists()
                else []
            )
            roles = sorted({r.get("role") for r in cost_rows})
            models = sorted({r.get("model") for r in cost_rows if r.get("model")})
            total_usd = sum(r.get("usd") or 0.0 for r in cost_rows)

            haiku_rows = [r for r in cost_rows if "haiku" in str(r.get("model") or "").lower()]
            haiku_in = sum(r.get("in") or 0 for r in haiku_rows)
            haiku_cached = sum(r.get("cached") or 0 for r in haiku_rows)
            haiku_usd = sum(r.get("usd") or 0.0 for r in haiku_rows)
            haiku_cache_pct = (100.0 * haiku_cached / haiku_in) if haiku_in else 0.0

            ds_rows = [r for r in cost_rows if "deepseek" in str(r.get("model") or "").lower()]
            ds_in = sum(r.get("in") or 0 for r in ds_rows)
            ds_cached = sum(r.get("cached") or 0 for r in ds_rows)
            ds_usd = sum(r.get("usd") or 0.0 for r in ds_rows)
            ds_cache_pct = (100.0 * ds_cached / ds_in) if ds_in else 0.0

            results["both DeepSeek and Haiku models traced across roles"] = (
                bool(ds_rows) and bool(haiku_rows) and {"orchestrator", "builder", "verifier"} <= set(roles)
            )
            results["Haiku prompt-cache hit rate > 0% (F1 CacheBreakpoints active)"] = haiku_cached > 0

            trace_text = "".join(f.read_text() for f in (p.harness / "runs").rglob("trace.jsonl"))
            results["zero OpenRouter key leaks in traces"] = "sk-or-v1-" not in trace_text
            results["zero unexpected interrupts"] = not unexpected_asks

            print(
                f"\nmetrics ({time.time() - t0:.0f}s):\n"
                f"  total calls={len(cost_rows)} roles={roles} models={models} total_cost=${total_usd:.4f}\n"
                f"  deepseek: calls={len(ds_rows)} in={ds_in} cached={ds_cached} ({ds_cache_pct:.1f}%) cost=${ds_usd:.4f}\n"
                f"  haiku:    calls={len(haiku_rows)} in={haiku_in} cached={haiku_cached} ({haiku_cache_pct:.1f}%) cost=${haiku_usd:.4f}\n"
                f"  verdicts: {[(tn, v.overall, len(v.checks)) for tn, v in all_verdicts]}"
            )
            if not all(results.values()):
                print("\n--- Failed diagnostics ---")
                if t1_report:
                    print("Latest RunReport:\n", t1_report.format_for_agent())
                print("Final gate:", evaluate_gate(p, sess.ledger).failures)
                print("\n--- UI tail ---\n", rendered[-3000:])
    finally:
        await sess.supervisor.stop()
        sess.stack.down(volumes=True)
        shutil.rmtree(root, ignore_errors=True)

    print()
    for k, ok in results.items():
        print(("PASS" if ok else "FAIL"), k)
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
