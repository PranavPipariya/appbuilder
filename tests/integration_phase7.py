"""Phase 7 against a real stack, no model calls. Run: uv run python tests/integration_phase7.py"""
import base64, json, shutil, tempfile
from pathlib import Path
from appbuilder.workspace import Project
from appbuilder.stack import Stack
from appbuilder.ledger import Ledger
from appbuilder.runnerjs import run_browser
from appbuilder.explorer import DOM_JS, PROBE_JS, SHOT_JS
from appbuilder.checks import VerificationRunner, record_hashes

root = Path(tempfile.mkdtemp(prefix="ab-p7-", dir=Path.home() / "appbuilder-projects"))
p = Project.create("p7", root=root); stack = Stack(p); results = {}
try:
    stack.up()
    dom = run_browser(stack, DOM_JS % {"route": json.dumps("/notes"), "signed_in": "true"})
    testids = {i[2] for i in dom.get("items", [])}
    print("dom:", dom.get("status"), sorted(t for t in testids if t)[:8])
    results["DOM snapshot shows the page's test ids after sign-up"] = {"note-input", "note-submit"} <= testids

    ok_body = 'await signUp(page); await page.goto("/notes"); await page.getByTestId("note-input").fill("hello"); await page.getByTestId("note-submit").click(); await page.getByTestId("note-item").first().waitFor(); await page.reload(); expectTrue(await page.getByTestId("note-item").count() === 1, "note persists");'
    bad_body = 'await signUp(page); await page.goto("/notes"); expectTrue(await page.getByTestId("note-item").count() === 3, "three notes exist");'
    runs_ok = [run_browser(stack, PROBE_JS % {"body": ok_body}) for _ in range(2)]
    runs_bad = [run_browser(stack, PROBE_JS % {"body": bad_body}) for _ in range(2)]
    results["passing probe passes twice"] = all(not r.get("__error") and not r.get("__console_errors") for r in runs_ok)
    results["failing probe fails twice with its expectation"] = all("EXPECTATION: three notes exist" in (r.get("__error") or "") for r in runs_bad)

    shots = run_browser(stack, SHOT_JS % {"routes": json.dumps(["/notes"])}, timeout=300)
    keys = sorted(k for k in shots if not k.startswith("__"))
    png = base64.b64decode(shots[keys[0]]["png"]) if keys else b""
    print("shots:", keys, len(png), "bytes")
    results["screenshots at desktop and mobile"] = keys == ["desktop/notes", "mobile/notes"] and png[:4] == b"\x89PNG"

    led = Ledger(p.harness / "intent")
    eid = led.propose(title="Notes persist", statement="x", source="stated", by="intent"); led.set_status(eid, "approved", by="user")
    led.link_check(eid, "AC-01a")
    (p.harness / "hidden" / "variants.spec.ts").write_text('''import { test, expect } from "@playwright/test";
test("[AC-01a-h1] the home page has a heading", async ({ page }) => { await page.goto("/"); await expect(page.getByTestId("home-title")).toBeVisible(); });
test("[AC-01a-h2] a note with an apostrophe in it persists", async ({ page }) => { await page.goto("/"); await expect(page.getByText("O'Brien secret value")).toBeVisible({ timeout: 2000 }); });
''')
    record_hashes(p.harness)
    runner = VerificationRunner(stack, led, workers=1, test_env=False)
    hidden, ok = runner._run_hidden_suite("r1")
    print("hidden:", [(c.id, c.status, c.symptom) for c in hidden])
    results["hidden variants run in their own pass"] = len(hidden) == 2 and not ok
    results["raw hidden results stay in .harness/hidden/runs"] = (p.harness / "hidden" / "runs" / "r1" / "report.json").exists()
    failed = next(c for c in hidden if c.status != "pass")
    results["builder-facing symptom has no values or evidence"] = failed.evidence_path is None and "O'Brien" not in (failed.symptom or "") and failed.ledger_id == "I-01"
finally:
    stack.down(volumes=True); shutil.rmtree(root)
for k, v in results.items():
    print(("PASS" if v else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
