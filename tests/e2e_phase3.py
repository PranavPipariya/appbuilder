"""Phase 3 end-to-end against a real Docker stack and real OpenRouter model (deepseek-v4-flash).

Drives the orchestrator + builder subagent with a hand-made approved ledger (plus one
deferred and one unapproved proposed entry) and a frozen UI contract. Checks:
- orchestrator delegates to builder; subagent events mapped to [builder]
- template example `notes` scaffolding removed
- approved `/bookmarks` page + `/api/bookmarks` (401 unauthenticated) + DB migration
- deferred entry visibly stubbed; unapproved proposed entry NOT built
- typecheck + lint + boot gate pass; preview URL reported
- turn committed once cleanly; /undo reverts cleanly
- no OpenRouter key in traces; reports actual model calls, cache hits, and $ spent

Run: uv run python tests/e2e_phase3.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from rich.console import Console

from appbuilder.config import Profile, Settings, clean_env
from appbuilder.orchestrator import build_orchestrator
from appbuilder.stack import _run
from appbuilder.supervise import boot_gate
from appbuilder.ui import Session
from appbuilder.workspace import Project


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="ab-e2e3-", dir=Path.home() / "appbuilder-projects"))
    p = Project.create("bookmarks-e2e", root=root)
    console = Console(record=True)
    settings = Settings()
    sess = Session(p, settings, Profile(kind="developer"), console)
    unexpected_asks: list[str] = []

    async def _no_hang_ask(prompt: str) -> str:
        unexpected_asks.append(prompt)
        print("  [UNEXPECTED INTERRUPT]:", prompt)
        return "n"

    sess.ask = _no_hang_ask  # type: ignore[method-assign]

    # Hand-made approved ledger (Phase 2 Plan mode arrives once the holdout hash lands)
    i1 = sess.ledger.propose(
        title="Bookmarks CRUD & API",
        statement=(
            "Signed-in users can create and list their own bookmarks (title and url) at /bookmarks "
            "and via GET/POST /api/bookmarks scoped by session owner_id (401 when signed out). "
            "Remove the template's example notes scaffolding (pages, API, server helper, and note table)."
        ),
        source="stated",
        category="feature",
        reversibility="irreversible",
    )
    sess.ledger.set_status(i1, "approved", by="user")

    i2 = sess.ledger.propose(
        title="Bookmarks home page",
        statement="The home page (/) shows the heading 'Bookmarks' and links to /bookmarks, /sign-in, and /sign-up (no link to /notes).",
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

    sess.ledger.propose(
        title="Dark mode toggle",
        statement="Add a theme toggle button in the header to switch between light and dark themes.",
        source="expanded",
        category="design",
    )  # stays PROPOSED — must NOT be built!

    # Frozen UI contract
    contract = {
        "routes": ["/", "/bookmarks", "/api/bookmarks", "/sign-in", "/sign-up"],
        "testids": {
            "/": ["home-title", "nav-bookmarks"],
            "/bookmarks": ["bookmark-title-input", "bookmark-url-input", "bookmark-submit", "bookmarks-list", "deferred-import"],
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
            )
            print("running build turn...")
            await sess.run_turn("Build the approved items in the intent ledger now, and verify the preview URL.")

            # Inspect filesystem & git state
            results["turn 1 committed cleanly"] = (
                p.meta["turn"] == 1
                and p.dirty_files() == []
                and p.git("log", "-1", "--pretty=%s").startswith("turn 1:")
            )
            results["notes scaffolding removed"] = (
                not (p.app / "src" / "app" / "notes" / "page.tsx").exists()
                and not (p.app / "src" / "app" / "api" / "notes" / "route.ts").exists()
            )
            results["bookmarks page and API created"] = (
                (p.app / "src" / "app" / "bookmarks" / "page.tsx").exists()
                and (p.app / "src" / "app" / "api" / "bookmarks" / "route.ts").exists()
            )
            bm_src = (p.app / "src" / "app" / "bookmarks" / "page.tsx").read_text() if (p.app / "src" / "app" / "bookmarks" / "page.tsx").exists() else ""
            all_src = "\n".join(f.read_text(errors="replace") for f in (p.app / "src").rglob("*.ts*"))
            results["deferred entry visibly stubbed"] = "deferred-import" in bm_src or "deferred" in bm_src.lower()
            results["unapproved dark mode toggle not built"] = "dark mode" not in all_src.lower() and "themetoggle" not in all_src.lower()

            # Static checks inside container
            tc = _run(["docker", "exec", "-w", "/app", sess.stack.container("web"), "pnpm", "typecheck"], check=False, timeout=180)
            ln = _run(["docker", "exec", "-w", "/app", sess.stack.container("web"), "pnpm", "lint"], check=False, timeout=180)
            results["pnpm typecheck passes"] = tc.returncode == 0
            results["pnpm lint passes"] = ln.returncode == 0

            # Boot gate + unauthenticated API 401 check from runner container
            boot1 = await sess.supervisor.gate()
            print("post-build boot gate:", boot1.summary().replace("\n", " | "))
            route_map = dict(boot1.routes)
            results["post-build boot gate passes"] = boot1.ok and "/" in route_map and "/bookmarks" in route_map
            results["/api/bookmarks rejects unauthenticated (401)"] = route_map.get("/api/bookmarks") == 401

            # Check /preview and /undo commands
            await sess.command("/preview")
            sha_before_undo = p.head()
            await sess.command("/undo")
            results["/undo reverts turn 1 cleanly"] = (
                p.head() != sha_before_undo
                and p.dirty_files() == []
                and (p.app / "src" / "app" / "notes" / "page.tsx").exists()
                and not (p.app / "src" / "app" / "bookmarks" / "page.tsx").exists()
            )

            # Trace & UI checks
            rendered = console.export_text()
            results["subagent mapped to [builder] in UI"] = "[builder]" in rendered
            results["preview URL printed after boot gate"] = f"localhost:{p.meta['port']}" in rendered

            cost_rows = [json.loads(l) for l in (p.harness / "cost.jsonl").read_text().splitlines()] if (p.harness / "cost.jsonl").exists() else []
            roles = sorted({r.get("role") for r in cost_rows})
            models = sorted({r.get("model") for r in cost_rows if r.get("model")})
            total_usd = sum(r.get("usd") or 0.0 for r in cost_rows)
            total_in = sum(r.get("in") or 0 for r in cost_rows)
            total_cached = sum(r.get("cached") or 0 for r in cost_rows)
            cache_pct = (100.0 * total_cached / total_in) if total_in else 0.0
            results["both orchestrator and builder traced"] = "orchestrator" in roles and "builder" in roles
            trace_text = "".join(f.read_text() for f in (p.harness / "runs").rglob("trace.jsonl"))
            results["no OpenRouter key in traces"] = "sk-or-v1-" not in trace_text
            print(
                f"\nmetrics ({time.time() - t0:.0f}s): calls={len(cost_rows)} roles={roles} models={models} "
                f"in={total_in} cached={total_cached} ({cache_pct:.1f}%) cost=${total_usd:.4f}"
            )
            if not all(results.values()):
                print("\n--- UI tail ---")
                print(rendered[-2500:])
                if tc.returncode != 0:
                    print("\n--- typecheck ---\n", (tc.stdout + tc.stderr)[-1200:])
                if ln.returncode != 0:
                    print("\n--- lint ---\n", (ln.stdout + ln.stderr)[-1200:])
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
