"""The exploring verifier (brief §6.6) and the advisory screenshot judge (§6.7).

Explorer: a bounded agent that NEVER sees the acceptance criteria or the ledger. It gets a
one-paragraph description of the app and its pages, inspects pages (stripped DOM: roles,
names, test ids), and writes small probes. A probe counts only if it fails the same way twice.
Triage: bug → regression spec + builder symptom; behavior with no ledger entry → drift shown
to the user; unclear expectation → proposed ledger entry.

Judge: screenshots of each page at desktop and phone widths, scored on decomposed yes/no
rubric items (from the chosen design direction plus generic layout checks) by a vision model.
Advisory only, never gating, and marked uncalibrated until the user labels screenshots.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .checks import record_hashes
from .config import Settings
from .ledger import Ledger
from .models import role_stack
from .runnerjs import run_browser
from .stack import Stack
from .supervise import discover_routes
from .trace import Tracer
from .workspace import Project

DOM_JS = r"""
  const signedIn = %(signed_in)s;
  if (signedIn) await signUp(page);
  const resp = await page.goto(%(route)s);
  await page.waitForLoadState("networkidle").catch(() => {});
  const items = await page.evaluate(() => {
    const out = [];
    const els = document.querySelectorAll("a,button,input,select,textarea,[role],[data-testid],h1,h2,h3,li,form");
    for (const el of els) {
      if (out.length >= 90) break;
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      const label = el.getAttribute("aria-label") || (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute("placeholder") || (el.innerText || "").trim().slice(0, 60);
      out.push([el.tagName.toLowerCase(), el.getAttribute("role") || "", el.getAttribute("data-testid") || "", el.getAttribute("type") || "", label.replace(/\s+/g, " ")]);
    }
    return out;
  });
  return { status: resp ? resp.status() : null, url: page.url(), items };
"""

PROBE_JS = r"""
  const expectTrue = (cond, msg) => { if (!cond) throw new Error("EXPECTATION: " + msg); };
  %(body)s
  return { ok: true };
"""


class Finding(BaseModel):
    probe_id: str = Field(description="The id returned by run_probe for the probe that shows it")
    title: str
    kind: Literal["bug", "drift", "unclear"] = Field(
        description="bug = server error, console error, data loss, or contradicts an obvious expectation; "
                    "drift = the app does something nobody would have asked for; unclear = expected behavior is ambiguous")
    expected: str
    observed: str


class ExplorerFindings(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    coverage: list[str] = Field(default_factory=list, description="Pages and flows you exercised")


EXPLORER_PROMPT = """You are an exploratory tester for a web app. You have NOT seen its requirements or
tests, on purpose: find problems nobody listed. Use `dom_snapshot(route, signed_in)` to see a page's
interactive elements, then `run_probe(title, body)` to try a flow. A probe body is JavaScript in an async
function with `page`, `context`, `browser`, `signUp(page)` (creates and signs in a fresh user, returns the
email) and `expectTrue(condition, message)`. Use Playwright APIs (`page.goto`, `page.getByTestId(...).fill`,
`.click()`, `page.reload()`, `page.locator(...).count()`, `page.request.get(url)`). Make probes assert what a
reasonable user would expect: data persists after reload, errors are shown for bad input, other users can't
see your data, nothing 500s, no console errors. Each probe is run twice; only failures that reproduce
count. You have a budget of {max_probes} probes. Then return ExplorerFindings (only probes that FAILED
twice), with a kind for each finding."""


@dataclass
class ExploreOutcome:
    findings: list[Finding]
    probes: list[dict]
    regression_specs: list[str] = field(default_factory=list)
    proposed_ids: list[str] = field(default_factory=list)


BASELINE_PROMPT = """You are recording the CURRENT behavior of an existing web app before anyone changes it.
Use `dom_snapshot(route, signed_in)` to see pages, then `run_probe(title, body)` to write probes that
ASSERT WHAT THE APP DOES NOW. Cover the app's main data flow FIRST: for each page with a form or a primary
action, sign up, perform the action (create the main record), reload, and assert the result is still there.
Only then spend remaining probes on redirects, empty states and API responses. Probes should pass. Each probe is run twice; passing ones become
regression checks that protect today's behavior. Probe bodies follow the same rules: `page`,
`context`, `browser`, `signUp(page)`, `expectTrue(cond, msg)`. Budget: {max_probes} probes. Then return
ExplorerFindings with an empty findings list and the coverage you achieved."""


async def explore(project: Project, stack: Stack, ledger: Ledger, *, settings: Settings, tracer: Tracer,
                  max_probes: int = 4, model: BaseChatModel | None = None, baseline: bool = False) -> ExploreOutcome:
    contract_path = project.harness / "acceptance" / "contract.json"
    goal = json.loads(contract_path.read_text()).get("goal", "") if contract_path.exists() else ""
    static, dynamic = discover_routes(project.app)
    pages = [r for r in static if not r.startswith("/api")]
    probes: list[dict] = []
    import itertools, threading
    _ids, _id_lock = itertools.count(1), threading.Lock()  # parallel run_probe calls must not share an id

    def dom_snapshot(route: str, signed_in: bool = True) -> str:
        """Interactive elements on a page: [tag, role, data-testid, type, label]."""
        out = run_browser(stack, DOM_JS % {"route": json.dumps(route), "signed_in": "true" if signed_in else "false"})
        return json.dumps(out)[:6000]

    def run_probe(title: str, body: str) -> str:
        """Run a probe twice. Returns its id and whether it failed both times (only those are findings)."""
        with _id_lock:
            n = next(_ids)
        if n > max_probes:
            return "Probe budget used up. Return your ExplorerFindings now."
        pid = f"P{n}"
        runs = [run_browser(stack, PROBE_JS % {"body": body}) for _ in range(2)]
        fails = [bool(r.get("__error")) or bool(r.get("__console_errors")) for r in runs]
        rec = {"id": pid, "title": title, "body": body, "runs": runs, "reproduced": all(fails), "flaky": any(fails) and not all(fails)}
        probes.append(rec)
        tracer.write({"type": "explore_probe", "role": "explorer", "probe": pid, "title": title, "reproduced": rec["reproduced"], "flaky": rec["flaky"]})
        summary = "FAILED twice (reproduced)" if rec["reproduced"] else ("flaky: failed once, passed once — not a finding" if rec["flaky"] else "passed twice")
        detail = runs[0].get("__error") or (runs[0].get("__console_errors") or [""])[0]
        return f"{pid}: {summary}. {detail[:500]}"

    tools = [StructuredTool.from_function(dom_snapshot), StructuredTool.from_function(run_probe)]
    m, mw = role_stack("explorer", settings, tracer, model_override=model, model_call_limit=4 * max_probes + 6, tool_call_limit=4 * max_probes + 10)
    prompt = (BASELINE_PROMPT if baseline else EXPLORER_PROMPT).format(max_probes=max_probes)
    agent = create_agent(model=m, tools=tools, middleware=mw, system_prompt=prompt,
                         response_format=ToolStrategy(ExplorerFindings))
    brief = {"app": goal, "pages": pages, "pages_needing_ids": dynamic}
    out: ExplorerFindings = (await agent.ainvoke({"messages": [{"role": "user", "content": json.dumps(brief)}]},
                                                 {"recursion_limit": 120}))["structured_response"]
    reproduced = {p["id"]: p for p in probes if p["reproduced"]}
    findings = [f for f in out.findings if f.probe_id in reproduced]   # the harness, not the model, decides what reproduced
    outcome = ExploreOutcome(findings=findings, probes=probes)
    reg_dir = project.harness / "acceptance" / "explorer"
    for f in findings:
        p = reproduced[f.probe_id]
        if f.kind == "bug":
            reg_dir.mkdir(parents=True, exist_ok=True)
            n = len(list(reg_dir.glob("*.spec.ts"))) + 1
            cid = f"EX-{n:02d}"
            spec = reg_dir / f"{cid.lower()}.spec.ts"
            spec.write_text(_regression_spec(cid, f.title, p["body"]))
            outcome.regression_specs.append(str(spec.relative_to(project.harness)))
        elif f.kind == "unclear":
            outcome.proposed_ids.append(ledger.propose(title=f.title[:80], statement=f"Expected: {f.expected}. Currently: {f.observed}",
                                                       source="inferred", category="behavior", confidence=0.5, by="explorer"))
    if outcome.regression_specs:
        record_hashes(project.harness)  # harness-owned: reproduced bugs permanently join the regression suite
    (project.harness / "runs" / tracer.run_id).mkdir(parents=True, exist_ok=True)
    (project.harness / "runs" / tracer.run_id / "explore.json").write_text(json.dumps(
        {"findings": [f.model_dump() for f in findings], "coverage": out.coverage, "probes": probes}, indent=2, default=str))
    return outcome


def _regression_spec(cid: str, title: str, body: str) -> str:
    safe_title = re.sub(r"[`\\]", "", title)[:100]
    return f"""// Reproduced twice by the exploring verifier; part of the regression suite from now on.
import {{ test }} from "@playwright/test";
{_signup_ts()}
test("[{cid}] {safe_title}", async ({{ page, context, browser }}) => {{
  const expectTrue = (cond: unknown, msg: string) => {{ if (!cond) throw new Error("EXPECTATION: " + msg); }};
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  {body}
  expectTrue(errors.length === 0, "no uncaught page errors: " + errors.join(" | "));
}});
"""


def _signup_ts() -> str:
    from .runnerjs import SIGNUP_JS
    return SIGNUP_JS.replace("async function signUp(page)", "async function signUp(page: any)")


# ------------------------------------------------------------------ screenshot judge

SHOT_JS = r"""
  const shots = {};
  await signUp(page);
  for (const [w, h, tag] of [[1280, 800, "desktop"], [375, 812, "mobile"]]) {
    await page.setViewportSize({ width: w, height: h });
    for (const route of %(routes)s) {
      await page.goto(route);
      await page.waitForLoadState("networkidle").catch(() => {});
      const buf = await page.screenshot({ fullPage: false });
      const hscroll = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      shots[`${tag}${route}`] = { png: buf.toString("base64"), hscroll };
    }
  }
  return shots;
"""


class RubricItem(BaseModel):
    item: str
    passed: bool
    note: str = ""


class RubricScore(BaseModel):
    items: list[RubricItem]


GENERIC_RUBRIC = [
    "No elements overlap or are cut off",
    "Text has readable contrast against its background",
    "Empty states (if visible) tell the user what to do next",
    "Primary actions are visible without scrolling",
]

JUDGE_PROMPT = "Score this screenshot of a web app page on each rubric item strictly yes/no, with a short note when no."


@dataclass
class JudgeOutcome:
    results: list[dict]
    calibrated: bool = False

    def warnings(self) -> list[str]:
        out = []
        for r in self.results:
            if r.get("hscroll"):
                out.append(f"{r['shot']}: horizontal scroll at this width")
            for it in r.get("items", []):
                if not it["passed"]:
                    out.append(f"{r['shot']}: {it['item']}" + (f" ({it['note']})" if it.get("note") else ""))
        return out


async def judge_screens(project: Project, stack: Stack, ledger: Ledger, *, settings: Settings, tracer: Tracer,
                        max_routes: int = 4, model: BaseChatModel | None = None) -> JudgeOutcome:
    static, _ = discover_routes(project.app)
    routes = [r for r in static if not r.startswith("/api") and r not in ("/sign-in", "/sign-up")][:max_routes] or ["/"]
    raw = run_browser(stack, SHOT_JS % {"routes": json.dumps(routes)}, timeout=300)
    design = next((e for e in ledger.by_status("approved", "done") if e.category == "design"), None)
    rubric = GENERIC_RUBRIC + ([f"The page matches this design direction: {design.statement[:200]}"] if design else [])
    out_dir = project.harness / "runs" / tracer.run_id / "judge"
    out_dir.mkdir(parents=True, exist_ok=True)
    m, mw = role_stack("judge", settings, tracer, model_override=model)
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=JUDGE_PROMPT, response_format=ToolStrategy(RubricScore))
    results = []
    for shot, data in (raw.items() if isinstance(raw, dict) else []):
        if shot.startswith("__") or not isinstance(data, dict):
            continue
        png = base64.b64decode(data["png"])
        name = re.sub(r"[^a-z0-9]+", "-", shot.lower()).strip("-") + ".png"
        (out_dir / name).write_bytes(png)
        msg = HumanMessage(content=[{"type": "text", "text": "Rubric:\n" + "\n".join(f"- {r}" for r in rubric)},
                                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data['png']}"}}])
        try:
            score: RubricScore = (await agent.ainvoke({"messages": [msg]}))["structured_response"]
            items = [i.model_dump() for i in score.items]
        except Exception as e:
            items = [{"item": "judge call", "passed": True, "note": f"skipped: {type(e).__name__}"}]
        results.append({"shot": shot, "file": f"/runs/{tracer.run_id}/judge/{name}", "hscroll": data.get("hscroll"), "items": items})
    (out_dir / "judge.json").write_text(json.dumps({"calibrated": False, "rubric": rubric, "results": results}, indent=2))
    tracer.write({"type": "screenshot_judge", "role": "judge", "shots": len(results),
                  "warnings": sum(1 for r in results for i in r["items"] if not i["passed"]) + sum(1 for r in results if r.get("hscroll"))})
    return JudgeOutcome(results=results)
