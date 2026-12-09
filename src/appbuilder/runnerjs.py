"""Run small Playwright scripts inside the project's runner container (the verifier's browser).

Used by the explorer (DOM snapshots, reproducible probes) and the screenshot judge. Scripts are
copied in per run; nothing is mounted. Every script can sign up a fresh user through the
template's auth form conventions (email-input / password-input / sign-up-submit).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import uuid
from pathlib import Path

from .redact import REDACTOR
from .stack import Stack, _run

SIGNUP_JS = r"""
async function signUp(page) {
  const run = Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  const email = `probe-${run}@example.test`;
  await page.goto("/sign-up");
  await page.getByTestId("email-input").fill(email);
  const pws = page.locator('input[type="password"]');
  for (let i = 0; i < await pws.count(); i++) await pws.nth(i).fill("probe-password-123");   // incl. "Confirm password" (F87)
  const name = page.getByTestId("name-input");
  if (await name.count()) await name.fill("Probe User");
  await page.getByTestId("sign-up-submit").click();
  await page.waitForURL((u) => !u.pathname.includes("/sign-up"), { timeout: 15000 });
  return email;
}
"""


def run_node(stack: Stack, script: str, *, timeout: int = 180, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Copy a CommonJS script into the runner and execute it from /runner (so node_modules resolve).
    `env` overrides the runner's APP_URL / DB_RO_URL, e.g. to point at a clean test environment."""
    runner = stack.container("runner")
    name = f"probe-{uuid.uuid4().hex[:8]}.cjs"
    with tempfile.NamedTemporaryFile("w", suffix=".cjs", delete=False) as f:
        f.write(script)
        local = f.name
    try:
        _run(["docker", "cp", local, f"{runner}:/runner/{name}"], check=True, timeout=30)
        env_args = [a for k, v in (env or {}).items() for a in ("-e", f"{k}={v}")]
        # The timeout runs INSIDE the runner: killing only the `docker exec` client left node + Chromium running,
        # and leaked browsers filled the container's pids limit until nothing could start (F58).
        inner = ["timeout", "-k", "5", str(max(10, timeout - 10)), "node", name]
        try:
            p = _run(["docker", "exec", *env_args, "-w", "/runner", runner, *inner], check=False, timeout=timeout)
            code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            _run(["docker", "exec", runner, "pkill", "-KILL", "-f", name], check=False, timeout=30)
            code, out = 124, ""
        if code == 124:
            out += f"\n[script timed out after {max(10, timeout - 10)} s and was killed]"
        _run(["docker", "exec", runner, "rm", "-f", f"/runner/{name}"], check=False, timeout=30)
        return code, REDACTOR.text(out)
    finally:
        Path(local).unlink(missing_ok=True)


def browser_script(body: str, helpers: str = SIGNUP_JS) -> str:
    """Wrap an async body that receives (page, context, browser, signUp, base) in a launch/teardown harness."""
    return f"""
const {{ chromium }} = require("@playwright/test");
{helpers}
(async () => {{
  const base = process.env.APP_URL || "http://web:3000";
  const browser = await chromium.launch();
  const context = await browser.newContext({{ baseURL: base }});
  const page = await context.newPage();
  const consoleErrors = [];
  page.on("console", (m) => {{ if (m.type() === "error") consoleErrors.push(m.text().slice(0, 300)); }});
  page.on("pageerror", (e) => consoleErrors.push(("pageerror: " + e.message).slice(0, 300)));
  let out = {{}};
  try {{
    out = (await (async (page, context, browser, signUp, base) => {{ {body} }})(page, context, browser, signUp, base)) || {{}};
  }} catch (e) {{
    out = {{ __error: String(e && e.message || e).slice(0, 800) }};
  }}
  out.__console_errors = consoleErrors;
  console.log("__RESULT__" + JSON.stringify(out));
  await browser.close();
}})();
"""


def run_browser(stack: Stack, body: str, *, timeout: int = 180, env: dict[str, str] | None = None,
                helpers: str = SIGNUP_JS) -> dict:
    code, out = run_node(stack, browser_script(body, helpers), timeout=timeout, env=env)
    for line in reversed(out.splitlines()):
        if line.startswith("__RESULT__"):
            try:
                return json.loads(line[len("__RESULT__"):])
            except json.JSONDecodeError:
                break
    return {"__error": f"script failed (exit {code}): {out[-600:]}"}
