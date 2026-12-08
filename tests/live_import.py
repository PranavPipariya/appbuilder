"""Phase 10 live: import an existing app, record its behavior baseline with the real explorer,
confirm the baseline passes unchanged, then break one behavior and see whether the baseline
catches it. Costs about a cent. Run: uv run python tests/live_import.py"""
import asyncio, json, shutil, subprocess, tempfile
from pathlib import Path
from appbuilder.config import TEMPLATE_DIR, Settings
from appbuilder.importer import baseline_specs, create_imported_project, infer_conventions
from appbuilder.explorer import explore
from appbuilder.ledger import Ledger
from appbuilder.stack import Stack
from appbuilder.trace import Tracer
from appbuilder.checks import VerificationRunner

tmp = Path(tempfile.mkdtemp(prefix="ab-imp-", dir=Path.home() / "appbuilder-projects"))
src = tmp / "existing-notes"
shutil.copytree(TEMPLATE_DIR / "app", src, ignore=shutil.ignore_patterns("node_modules", ".next", "AGENTS.md"))
for f in (src / "src").rglob("*.ts*"):  # a real repo wouldn't carry our scaffolding markers
    f.write_text("\n".join(l for l in f.read_text().splitlines() if "TEMPLATE EXAMPLE" not in l and "TEMPLATE PLACEHOLDER" not in l) + "\n")
subprocess.run(["git", "-C", str(src), "init", "-q"]); subprocess.run(["git", "-C", str(src), "add", "-A"])
subprocess.run(["git", "-C", str(src), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "existing app"])
results = {}
proj, compat = create_imported_project(src, "existing notes", root=tmp / "projects")
print("compatibility:", compat.level, compat.reasons)
s, tr, led, st = Stack(proj), Tracer(harness_dir=proj.harness, phase="import"), Ledger(proj.harness / "intent"), Settings()
try:
    s.up()
    conv = asyncio.run(infer_conventions(proj, led, settings=st, tracer=tr))
    print("conventions:", [c.title for c in conv.conventions][:6])
    ex = asyncio.run(explore(proj, s, led, settings=st, tracer=tr, max_probes=4, baseline=True))
    for pr in ex.probes:
        print(f"  probe {pr['id']}: {pr['title'][:70]} → {'passed twice' if not pr['reproduced'] and not pr['flaky'] else 'FAILED' if pr['reproduced'] else 'flaky'}")
    ids = baseline_specs(proj, ex.probes)
    print("baseline checks:", ids)
    results["baseline recorded before any change"] = len(ids) >= 2
    runner = VerificationRunner(s, led, workers=1, test_env=False)
    rep = runner.run("baseline-unchanged")
    bl = {c.id: c.status for c in rep.checks if c.id.startswith("BL-")}
    print("unchanged app:", bl)
    results["baseline passes on the unchanged app"] = bool(bl) and all(v == "pass" for v in bl.values())
    page = proj.app / "src/app/notes/page.tsx"
    page.write_text(page.read_text().replace("<form action={addNote}", "<form"))   # an over-eager rewrite drops the form handler
    rep2 = runner.run("baseline-broken")
    bl2 = {c.id: c.status for c in rep2.checks if c.id.startswith("BL-")}
    print("after breaking note creation:", bl2)
    results["baseline catches a broken existing behavior"] = any(v != "pass" for v in bl2.values())
    print(f"cost ${tr.run_cost():.4f}")
finally:
    s.down(volumes=True); shutil.rmtree(tmp)
for k, v in results.items():
    print(("PASS" if v else "FAIL"), k)
