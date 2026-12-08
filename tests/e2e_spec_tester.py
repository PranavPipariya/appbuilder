"""Spec-tester mode end to end, against a real Docker stack and real models (~$0.15).

Turn 1: requirements in plain words (no test ids, no contract ids) → builder → verifier builds a clean
test environment (production build, fresh database) → the spec-only tester writes checks, each run
twice, and freezes what reproduced → every check passes there → gate → entries done.
Turn 2: an injected authorization regression → the tester's frozen check catches it → builder fixes →
green again. Also checks: no pre-build author, no command prompts, test env torn down, no key leak.

Run: uv run python tests/e2e_spec_tester.py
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

from appbuilder.checks import extract_all_spec_check_ids, verify_hashes
from appbuilder.config import Profile, Settings
from appbuilder.orchestrator import build_orchestrator
from appbuilder.stack import _run
from appbuilder.ui import Session
from appbuilder.verifier import Verdict, evaluate_gate, load_latest_run_report
from appbuilder.workspace import Project


def _inject_auth_bug(app_dir: Path) -> str:
    """Make the bookmarks API answer signed-out requests: compiles, lints, and breaks privacy."""
    for route in sorted((app_dir / "src" / "app" / "api").rglob("route.ts")):
        src = route.read_text()
        if "401" in src and "bookmark" in str(route).lower():
            route.write_text(src.replace("401", "200"))
            return f"every 401 → 200 in {route.relative_to(app_dir)}"
    return ""


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="ab-e2e-ut-", dir=Path.home() / "appbuilder-projects"))
    p = Project.create("bookmarks-ut", root=root)
    console = Console(record=True, width=140)
    sess = Session(p, Settings(budget_cap_usd=0.8), Profile(kind="product"), console)
    asks: list[str] = []
    verdicts: list[tuple[int, Verdict]] = []
    turn = {"n": 0}

    async def ask(prompt: str) -> str:
        asks.append(prompt)
        print("  [UNEXPECTED ASK]", prompt[:200])
        raise RuntimeError(f"unexpected question: {prompt[:120]}")  # fail fast; never loop on a fake answer
    sess.ask = ask  # type: ignore[method-assign]
    orig = sess._on_verdict
    sess._on_verdict = lambda v: (verdicts.append((turn["n"], v)), orig(v))[1]  # type: ignore[method-assign]

    led = sess.ledger
    i1 = led.propose(title="Save bookmarks", source="stated", category="feature", statement=(
        "A signed-in user can save a bookmark with a title and a link. It appears in their list right away "
        "and is still there after reloading the page."))
    i2 = led.propose(title="Bookmarks are private", source="stated", category="privacy", reversibility="irreversible", statement=(
        "Another user never sees someone else's bookmarks, and the bookmarks API refuses requests from "
        "signed-out visitors."))
    i3 = led.propose(title="Import from the browser", source="stated", statement="Import bookmarks from a browser extension.")
    for i in (i1, i2):
        led.set_status(i, "approved", by="user")
    led.set_status(i3, "deferred", by="user", reason="later")
    # The contract is only hints now: a goal and routes, no test ids.
    (p.harness / "acceptance" / "contract.json").write_text(json.dumps(
        {"goal": "A personal bookmarks app", "routes": ["/", "/bookmarks", "/sign-in", "/sign-up"], "elements": [], "seed_users": []}))

    results: dict[str, bool] = {}
    t0 = time.time()
    try:
        sess.stack.up(progress=lambda m: print("  ..", m))
        sess.supervisor.start()
        await sess.supervisor.gate()
        async with AsyncSqliteSaver.from_conn_string(str(p.checkpoint_db)) as cp:
            sess.agent = await build_orchestrator(p, sess.stack, sess.supervisor, led, sess.settings, sess.tracer, sess.steering,
                                                  sess.budget, sess.profile, cp, on_verdict=sess._on_verdict,
                                                  on_done_gate=sess._set_done_gate)
            turn["n"] = 1
            print("\n=== Turn 1: build → clean env → spec tester → verify ===")
            await sess.run_turn("Build the approved items in the plan and verify them.", plan_build=True)  # as after `approve`

            ids = extract_all_spec_check_ids(p.harness / "acceptance")
            results["tester wrote UT checks, no pre-build AC checks"] = bool(ids) and all(c.startswith("UT-") for c in ids)
            results["both requirements linked to a tester check"] = all(
                any(c.startswith("UT-") for c in led.entries[i].checks) for i in (i1, i2))
            results["hashes frozen and intact"] = verify_hashes(p.harness).ok
            rep = load_latest_run_report(p.harness)
            results["turn 1 green in the clean test environment"] = bool(
                rep and rep.static_ok and rep.regression_ok and rep.boot_ok and not rep.missing_ledger_checks
                and "fresh database" in rep.static["build"].summary)
            results["gate passed; requirements done, deferred untouched"] = (
                evaluate_gate(p, led).passed and led.entries[i1].status == "done" and led.entries[i2].status == "done"
                and led.entries[i3].status == "deferred")
            tester_runs = list((p.harness / "runs").glob("*/tester.json"))
            results["tester report saved with its probes"] = bool(tester_runs) and bool(json.loads(tester_runs[0].read_text())["probes"])

            turn["n"] = 2
            bug = _inject_auth_bug(p.app)
            print(f"\n=== Turn 2: injected {bug or 'NOTHING (no 401 found)'} ===")
            results["regression injected"] = bool(bug)
            await sess.run_turn("Something may have regressed. Run the verifier, fix whatever fails, and verify again.", plan_build=True)
            t2 = [v for n, v in verdicts if n == 2]
            results["tester's frozen check caught the regression"] = bool(t2) and t2[0].overall == "fail"
            results["fixed and green again, checks untouched"] = (
                bool(t2) and t2[-1].overall == "pass" and verify_hashes(p.harness).ok and evaluate_gate(p, led).passed)

            ps = _run(["docker", "ps", "-a", "--format", "{{.Names}}"], check=False, timeout=30).stdout
            results["test environment torn down"] = "checkweb" not in ps
            trace = "".join(f.read_text() for f in (p.harness / "runs").rglob("trace.jsonl"))
            results["no key in traces"] = "sk-or-v1-" not in trace
            results["no prompts mid-build"] = not asks

            rows = [json.loads(l) for l in (p.harness / "cost.jsonl").read_text().splitlines() if l.strip()]
            by_role: dict[str, float] = {}
            for r in rows:
                by_role[r.get("role", "?")] = by_role.get(r.get("role", "?"), 0) + (r.get("usd") or 0)
            print(f"\n{time.time() - t0:.0f}s · ${sum(by_role.values()):.4f} · " + " ".join(f"{k}=${v:.4f}" for k, v in sorted(by_role.items())))
            print("verdicts:", [(n, v.overall, sum(c.status == 'pass' for c in v.checks), len(v.checks)) for n, v in verdicts])
            for f in tester_runs:
                d = json.loads(f.read_text())
                print("tester:", json.dumps({k: d[k] for k in ("frozen", "untestable", "flaky", "unreported")})[:900])
            if not all(results.values()) and rep:
                print(rep.format_for_agent()[:3000])
                print(console.export_text()[-2500:])
    finally:
        await sess.supervisor.stop()
        sess.stack.down(volumes=True)
        shutil.rmtree(root, ignore_errors=True)
    print()
    for k, ok in results.items():
        print("PASS" if ok else "FAIL", k)
    return 0 if all(results.values()) else 1


async def _bounded() -> int:
    try:
        return await asyncio.wait_for(main(), timeout=45 * 60)
    except TimeoutError:
        print("FAIL timed out after 45 minutes")
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_bounded()))
