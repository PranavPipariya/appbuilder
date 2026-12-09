"""The spec-only user-tester: checks the app the way a user would, against the plan the user approved.

It sees the approved requirements in plain words, the app's goal and its page list, and a running
clean test environment. It never sees the code, the builder's summary, the contract's test ids or
the old checks. It looks at pages, writes a check per requirement as a short Playwright body, and
the harness runs every check twice in parallel against the test environment:

- passed twice or failed twice → reproducible: frozen as a regression check (`UT-NN`) linked to
  the requirement, hashed so nobody can edit it. A failing check stays failing until the app is
  fixed; the builder only ever sees its symptom.
- passed once and failed once → flaky: not frozen; the requirement is tried again next run.
- the tester can say a requirement can't be checked from the outside; that is raised to the user
  as a conflict instead of retried forever.

Each frozen check can carry a hidden variant (same behavior, different data) under /hidden/.
The harness, not the model, decides what reproduced (the explorer's rule).
"""

from __future__ import annotations

import concurrent.futures as cf
import itertools
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, ToolMessage
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .checks import record_hashes
from .config import Settings
from .ledger import Entry, Ledger
from .models import role_stack
from .runnerjs import run_browser
from .stack import Stack
from .supervise import discover_routes
from .trace import Tracer

# Helpers available to every check, in probes and in frozen specs alike. They find things the way
# a person does (labels, roles, visible text), with the template's test ids only as a fallback.
HELPERS_JS = r"""
async function firstVisible(cands) {
  for (const c of cands) { try { if (await c.count()) return c.first(); } catch (e) {} }
  return cands[cands.length - 1].first();
}
async function signUp(page, label = "user") {
  const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  // labels like "Validation User" or an email made invalid addresses that sign-up rightly refused (F68)
  const email = `${String(label).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 24) || "user"}-${id}@example.test`;
  const password = "test-password-123";
  await page.goto(new URL("/sign-up", process.env.APP_URL || "http://web:3000").toString());   // works in any browser context (F101)
  const name = page.getByLabel(/^\s*(full\s+)?name/i);
  if (await name.count()) await name.first().fill(label + " " + id.slice(-4));
  await (await firstVisible([page.getByLabel(/e-?mail/i), page.locator('input[type="email"]'), page.getByTestId("email-input")])).fill(email);
  // every password box, so a "Confirm password" field gets the same value (F87)
  const pws = page.locator('input[type="password"]');
  const npw = await pws.count();
  if (npw) { for (let i = 0; i < npw; i++) await pws.nth(i).fill(password); }
  else await (await firstVisible([page.getByLabel(/password/i), page.getByTestId("password-input")])).fill(password);
  await (await firstVisible([page.getByRole("button", { name: /sign ?up|create( an)? account|register|get started/i }), page.locator('button[type="submit"]')])).click();
  await page.waitForURL((u) => !u.pathname.includes("/sign-up"), { timeout: 15000 });
  return { email, password };
}
async function signIn(page, creds) {
  await page.goto(new URL("/sign-in", process.env.APP_URL || "http://web:3000").toString());
  await (await firstVisible([page.getByLabel(/e-?mail/i), page.locator('input[type="email"]')])).fill(creds.email);
  await (await firstVisible([page.locator('input[type="password"]'), page.getByLabel(/password/i)])).fill(creds.password);
  await (await firstVisible([page.getByRole("button", { name: /sign ?in|log ?in|continue/i }), page.locator('button[type="submit"]')])).click();
  await page.waitForURL((u) => !u.pathname.includes("/sign-in"), { timeout: 15000 });
}
async function dbQuery(sql, params = []) {
  const c = new PgClient({ connectionString: process.env.DB_RO_URL });
  await c.connect();
  try { return (await c.query(sql, params)).rows; } finally { await c.end(); }
}
const expectTrue = (cond, msg) => { if (!cond) throw new Error("EXPECTATION: " + msg); };
"""

# Imports differ by host: probes are CommonJS scripts, frozen checks are Playwright TypeScript specs.
PROBE_PRELUDE = 'const { expect } = require("@playwright/test");\nconst { Client: PgClient } = require("pg");\n'
SPEC_PRELUDE = 'import { test, expect } from "@playwright/test";\nimport { Client as PgClient } from "pg";\n'

LOOK_JS = r"""
  if (%(signed_in)s) await signUp(page, "looker");
  const resp = await page.goto(%(route)s);
  await page.waitForLoadState("networkidle").catch(() => {});
  const items = await page.evaluate(() => {
    const out = [];
    for (const el of document.querySelectorAll("a,button,input,select,textarea,label,[role],h1,h2,h3,p,li,form,[data-testid]")) {
      if (out.length >= 110) break;
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      const label = el.getAttribute("aria-label") || (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute("placeholder") || (el.innerText || "").trim().slice(0, 70);
      out.push([el.tagName.toLowerCase(), el.getAttribute("role") || "", el.getAttribute("type") || el.getAttribute("href") || "", label.replace(/\s+/g, " "), el.getAttribute("data-testid") || ""]);
    }
    return out;
  });
  return { status: resp ? resp.status() : null, url: page.url(), items };
"""

EXPLORE_JS = r"""
  const snap = async (pg) => {
    await pg.waitForLoadState("networkidle").catch(() => {});
    return await pg.evaluate(() => {
      const items = [];
      for (const el of document.querySelectorAll("a,button,input,select,textarea,[role],h1,h2,h3,[data-testid]")) {
        if (items.length >= 80) break;
        const r = el.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        items.push({tag: el.tagName.toLowerCase(), role: el.getAttribute("role") || "", name: (el.getAttribute("aria-label") || el.innerText || el.getAttribute("placeholder") || "").trim().replace(/\s+/g, " ").slice(0, 60),
                    testid: el.getAttribute("data-testid") || "", disabled: !!el.disabled || el.getAttribute("aria-disabled") === "true"});
      }
      return { url: location.href, text: document.body.innerText.replace(/\n{2,}/g, "\n").slice(0, 1500), items };
    });
  };
  const pages = {};
  const watch = (name, pg) => { pages[name] = pg; };
  watch("main", page);
  %(body)s
  const out = {};
  for (const [name, pg] of Object.entries(pages)) { try { out[name] = await snap(pg); } catch (e) { out[name] = { error: String(e).slice(0, 200) }; } }
  return out;
"""

PROBE_JS = r"""
  %(body)s
  return { ok: true };
"""

TESTER_PROMPT = """You are a careful QA tester. A user approved the requirements below for a web app. Check
each one the way that user would, by using the running app. You have NOT seen the code, the builder's notes
or any earlier tests, on purpose.

Tools:
- `look(route, signed_in)`: the visible elements of a page: [tag, role, type-or-href, label/text, test id].
- `explore(steps)`: run some steps ONCE and see the result. It returns each watched page's URL, visible text and
  elements (role, name, test id, disabled). `steps` is JavaScript like a check body; `page` is watched as "main",
  and `watch("guest", p2)` adds another page, e.g. a second user. Use it to learn how the app behaves after
  actions (after creating something, after a second user joins) BEFORE writing the check. It is never frozen
  or shown to anyone, but looks and explores share a small budget (about one per requirement), so explore a
  flow once and reuse what you learned for every requirement that flow covers. Never use `try_check` to dump
  or debug a page.
- `try_check(requirement_id, expectation, body, negative, variant_body)`: runs your check TWICE against a clean
  copy of the app (fresh database, production build) and tells you if it passed twice, failed twice or was
  flaky. `body` is JavaScript inside an async function with `page`, `context`, `browser`, `base` (the app URL),
  `signUp(page, label)` (signs up a brand-new user, returns {email, password}), `signIn(page, creds)`,
  `dbQuery(sql, params)` (read-only Postgres; quote the "user" table) and `expectTrue(condition, message)`.
  Use Playwright: `page.goto`, `page.getByRole(...)`, `page.getByLabel(...)`, `page.getByText(...)`,
  `.fill`, `.click`, `page.reload()`, `expect`-style waits like `await page.getByText(x).waitFor()`.
  A second user is `const ctx2 = await browser.newContext({ baseURL: base }); const p2 = await ctx2.newPage();`.
  `variant_body` (optional, for behavioral checks) tests the SAME behavior with different data: an apostrophe
  or emoji in a name, a long value, a second record.

Rules:
0. Learn just enough, then check. Write each requirement's `try_check` as soon as you know the words and states
   it needs; don't explore everything first. A requirement without a check counts for nothing, and your time
   is limited (F76: a tester explored 76 times and checked 1 of 23 requirements). A `try_check` is a real
   check, not a debugging step.
1. Write each check from the requirement first, then run it. `expectation` says in one plain sentence what a
   user should see, e.g. "after adding a book and reloading, the book is still listed under Want to read".
2. Find things like a person does: roles, labels, visible text. Use `look` first to learn the words on the
   page. Never rely on test ids unless there is no visible text.
3. Every check creates its own users and data inside the check. Never assume data from another check, and
   scope assertions to what this check created (other checks share the database).
4. When a check FAILS, decide whose fault it is. If the app doesn't do what the requirement says, that is a
   real failure: keep the check exactly as it is and report it. If your check was wrong about HOW to find
   something that the app clearly shows (a different button label), fix only how you find it. Never change
   WHAT you expect to make a check pass.
5. Before asserting something did NOT happen, wait for the request that would cause it to finish.
6. For privacy and security requirements, act like a curious second user: open the first user's URLs, and
   call the app's API while signed out, and expect to be refused. Signed out means a brand-new context that
   never signed in: `const anon = await browser.newContext({ baseURL: base }); await anon.request.get(url)`.
   (`page.request` shares the signed-in page's cookies, so it is NOT signed out.)
7. A privacy or security requirement covers EVERY route in `api_routes` it is about, including per-item routes
   (create a record, then use its real id) and every method a user could call (GET, POST, PATCH/PUT, DELETE).
   One check may cover several routes.
8. If a requirement can't be checked from outside (needs a real email inbox, a paid API, a long wait), say so.
9. Budget: about {budget} `try_check` calls. Check several requirements in parallel when you can.

Then return TesterReport: for each requirement, the `probe_id` of the check that best tests it (pass or
fail) or `cannot_test` with a reason."""


class RequirementResult(BaseModel):
    requirement_id: str
    probe_id: str | None = Field(default=None, description="The id try_check returned for the check that tests this requirement")
    cannot_test: str | None = Field(default=None, description="Why this can't be checked from outside, if so")


class TesterReport(BaseModel):
    results: list[RequirementResult]


class FailureReview(BaseModel):
    fault: Literal["app", "check", "unsure"] = Field(
        description="app = the app doesn't do what the requirement says; check = the check is wrong (looks for a "
                    "role/name/text the page doesn't use, bad timing, or expects more than the requirement)")
    reason: str = Field(description="One plain sentence, citing what the page showed")


REVIEW_PROMPT = """A QA check against a web app failed twice. Decide whose fault it is, using the page as it was
at the moment the check failed. "app": the app really doesn't do what the requirement says (the element or
behavior is missing or wrong). "check": the app does it, but the check looked for the wrong role, name or text,
waited wrongly, or expected more than the requirement asks. "unsure" if the snapshot doesn't settle it. Be
strict both ways: a failing check that is the check's fault would block the builder forever, and a real bug
waved through would ship."""


@dataclass
class Probe:
    id: str
    requirement_id: str
    expectation: str
    body: str
    negative: bool
    outcome: Literal["pass", "fail", "flaky"]
    error: str = ""
    variant_body: str = ""
    variant_outcome: Literal["pass", "fail", "flaky", ""] = ""
    variant_error: str = ""


@dataclass
class TesterOutcome:
    frozen: list[dict] = field(default_factory=list)       # {check_id, requirement_id, outcome, expectation}
    untestable: dict[str, str] = field(default_factory=dict)
    flaky: list[str] = field(default_factory=list)          # requirement ids
    unreported: list[str] = field(default_factory=list)     # requirement ids the tester didn't settle
    rejected: dict[str, str] = field(default_factory=dict)  # failing checks judged the check's fault, not frozen
    probes: list[Probe] = field(default_factory=list)

    def summary(self) -> str:
        p = sum(1 for f in self.frozen if f["outcome"] == "pass")
        parts = [f"{len(self.frozen)} check(s) written: {p} pass, {len(self.frozen) - p} fail"]
        if self.flaky:
            parts.append(f"{len(self.flaky)} flaky (retried next run)")
        if self.untestable:
            parts.append(f"{len(self.untestable)} can't be checked from outside")
        if self.rejected:
            parts.append(f"{len(self.rejected)} sent back (the check was wrong, not the app)")
        return " · ".join(parts)


def _outcome(runs: list[dict]) -> tuple[str, str]:
    fails = [bool(r.get("__error")) for r in runs]
    err = next((r.get("__error", "") for r in runs if r.get("__error")), "")
    if all(fails):
        return "fail", err
    if any(fails):
        return "flaky", err
    return "pass", ""


INFRA_DOWN = ("OCI runtime", "exit 128", "No such container", "Cannot connect to the Docker daemon")


def infra_down(out) -> str | None:
    """The test browser itself failed to start (not the app): say so instead of handing back an error the tester
    retries forever."""
    err = str(out.get("__error", "")) if isinstance(out, dict) else ""
    if any(m in err for m in INFRA_DOWN):
        return ("INFRASTRUCTURE: the test browser could not start (this is not the app's fault). Stop calling tools "
                "and return your TesterReport with the checks you have.")
    return None


# A spent look budget isn't a reason to stop: ForceChecks makes the next call a check. Counting it here ended a
# tester that had asked for five looks at once, before it could be forced to check anything (F107).
STOP_REPLIES = ("Time's up", "Check budget used up", "INFRASTRUCTURE:")


class DeadlineStop(AgentMiddleware):
    """The harness, not the model, ends a tester that should have stopped. Past the deadline it gets `grace` more
    model calls to hand in its report; after `refusals` tool replies telling it to stop (budget spent, browser down)
    it is ended too. Its checks are kept and the report is built from them (F57: groups kept calling tools after
    "time's up" until LangGraph's recursion limit; F58: 115 looks at a dead browser)."""

    def __init__(self, time_up, grace: int = 2, refusals: int = 3):
        super().__init__()
        self.time_up, self.grace, self.refusals, self.after = time_up, grace, refusals, 0

    def _check(self, state):
        told = sum(1 for m in state.get("messages", []) if isinstance(m, ToolMessage) and str(m.content).startswith(STOP_REPLIES))
        if self.time_up():
            self.after += 1
        if self.after <= self.grace and told < self.refusals:
            return None
        return {"messages": [AIMessage(content="STOPPED by the harness (time or budget); report built from the checks run.")],
                "jump_to": "end"}

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):
        return self._check(state)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        return self._check(state)


class ForceChecks(AgentMiddleware):
    """Once looking around is spent (or refused once), the tester can only call `try_check`, and must, until every
    requirement in its group has a check attempt. A cheap model looked at the same page ten times per slice and
    never wrote a check, so a whole smoke run proved nothing (F100). Being forced beats being told."""

    def __init__(self, wanted: set[str], attempted, looks_spent) -> None:
        super().__init__()
        self.wanted, self.attempted, self.looks_spent = wanted, attempted, looks_spent

    def _apply(self, request):
        told = any(isinstance(m, ToolMessage) and str(m.content).startswith("Look budget used up") for m in request.messages)
        if (self.looks_spent() or told) and (self.wanted - self.attempted()):
            only = [t for t in request.tools if getattr(t, "name", None) == "try_check"]
            if only:
                return request.override(tools=only, tool_choice="any")
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._apply(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._apply(request))


def fallback_results(group: list, probes: dict, tag: str) -> list[RequirementResult]:
    """When a tester agent can't hand in its report (it ran out of time or calls), the harness picks, per
    requirement, its most recent reproducible check from this group. Nothing finished is thrown away (F56)."""
    out = []
    for e in group:
        mine = [p for pid, p in probes.items() if p.requirement_id == e.id and pid.startswith(f"T{tag}") and p.outcome != "flaky"]
        if mine:
            out.append(RequirementResult(requirement_id=e.id, probe_id=mine[-1].id))
    return out


def split_groups(items: list, size: int = 5, max_groups: int = 4) -> list[list]:
    """Even groups of about `size`, at most `max_groups`, order kept."""
    if not items:
        return [[]]
    n = max(1, min(max_groups, -(-len(items) // size)))
    per = -(-len(items) // n)
    return [items[i:i + per] for i in range(0, len(items), per)]


def run_spec_tester(stack: Stack, ledger: Ledger, requirements: list[Entry], *, env: dict[str, str], settings: Settings,
                    tracer: Tracer, model: BaseChatModel | None = None, runner=run_browser, group_size: int = 5,
                    max_groups: int = 4, reviewer=None, time_limit_s: float = 240, quick: bool = False) -> TesterOutcome:
    """Check `requirements` against the running test environment and freeze what reproduced. Large plans are
    split into groups tested by parallel tester agents that share one browser pool and one freeze step."""
    project = stack.project
    contract = project.harness / "acceptance" / "contract.json"
    goal = json.loads(contract.read_text()).get("goal", "") if contract.exists() else ""
    static, dynamic = discover_routes(project.app)
    pages = [r for r in static if not r.startswith("/api")]
    api = sorted(r for r in [*static, *dynamic] if r.startswith("/api") and not r.startswith("/api/auth"))
    probes: dict[str, Probe] = {}
    probes_lock = threading.Lock()
    rejected: dict[str, str] = {}     # requirement → why its failing check was judged the check's fault
    import time as _time
    if len(requirements) > 16:      # big plans get a little longer; groups run in parallel (F76)
        time_limit_s = max(time_limit_s, 300)
    deadline = _time.monotonic() + time_limit_s   # a user once watched the tester think for 10+ minutes
    time_up = lambda: _time.monotonic() > deadline
    TIME_UP = "Time's up: return your TesterReport now with the checks you have (unfinished requirements are retried next run)."
    browsers = threading.Semaphore(3)   # runner has 1 GB: three Chromiums at a time, shared by every group

    def run_once(body: str) -> dict:
        with browsers:
            return runner(stack, PROBE_JS % {"body": body}, env=env, helpers=PROBE_PRELUDE + HELPERS_JS, timeout=150)

    looks = itertools.count(1)   # look + explore share one budget (F58: 115 looks in 90 s)
    looked = {"n": 0}
    look_cap = max(8, len(requirements) + 3 * max(1, min(max_groups, -(-len(requirements) // group_size))))  # F76, F97: a one-requirement privacy slice got 4 looks

    def look(route: str, signed_in: bool = True) -> str:
        """Visible elements of a page: [tag, role, type-or-href, label/text, test id]."""
        if time_up():
            return TIME_UP
        looked["n"] = next(looks)
        if looked["n"] > look_cap:
            return "Look budget used up: write your checks now with what you've learned."
        with browsers:
            out = runner(stack, LOOK_JS % {"route": json.dumps(route), "signed_in": "true" if signed_in else "false"},
                         env=env, helpers=PROBE_PRELUDE + HELPERS_JS, timeout=120)
        return infra_down(out) or json.dumps(out)[:7000]

    def explore(steps: str) -> str:
        """Run steps once and return what each watched page shows afterwards (URL, text, elements). Never frozen."""
        if time_up():
            return TIME_UP
        looked["n"] = next(looks)
        if looked["n"] > look_cap:
            return "Look budget used up: write your checks now with what you've learned."
        with browsers:
            out = runner(stack, EXPLORE_JS % {"body": steps}, env=env, helpers=PROBE_PRELUDE + HELPERS_JS, timeout=150)
        tracer.write({"type": "tester_explore", "role": "tester", "error": str(out.get("__error", ""))[:200]})
        return infra_down(out) or json.dumps(out)[:9000]

    def test_group(group: list[Entry], tag: str) -> list[RequirementResult]:
        wanted = {e.id for e in group}
        ids, lock = itertools.count(1), threading.Lock()
        budget = 2 * len(group) + 4

        def try_check(requirement_id: str, expectation: str, body: str, negative: bool = False, variant_body: str = "") -> str:
            """Run a check twice (and its variant twice). Returns its id and whether it passed, failed or was flaky."""
            if requirement_id not in wanted:
                return f"{requirement_id} is not one of the requirements you were given."
            if len(expectation.split()) < 3 or re.search(r"(?i)\b(debug\w*|dump\w*)\b", expectation):
                # F89: a check titled "debug" got frozen. Looking around is what `explore` is for.
                return ("Not a check: `expectation` must say what a user should see for this requirement. "
                        "To look around, use `explore`.")
            if time_up():
                return TIME_UP
            with lock:
                n = next(ids)
            if n > budget:
                return "Check budget used up. Return your TesterReport now."
            if quick:
                # Slice check on the dev server (F95): one run; only a failure gets a confirming second run.
                variant_body = ""
                runs = [run_once(body)]
                if runs[0].get("__error"):
                    runs.append(run_once(body))
                outcome, err = _outcome(runs) if len(runs) == 2 else ("pass", "")
            else:
                bodies = [body, body] + ([variant_body, variant_body] if variant_body.strip() else [])
                with cf.ThreadPoolExecutor(max_workers=len(bodies)) as pool:
                    runs = list(pool.map(run_once, bodies))
                outcome, err = _outcome(runs[:2])
            probe = Probe(f"T{tag}{n}", requirement_id, expectation.strip()[:200], body, negative, outcome, err[:600], variant_body)  # type: ignore[arg-type]
            if variant_body.strip():
                probe.variant_outcome, probe.variant_error = _outcome(runs[2:])  # type: ignore[assignment]
            with probes_lock:
                probes[probe.id] = probe
            tracer.write({"type": "tester_check", "role": "tester", "probe": probe.id, "requirement": requirement_id,
                          "outcome": outcome, "variant": probe.variant_outcome})
            text = {"pass": "passed twice", "fail": "FAILED twice (reproduced)", "flaky": "flaky: passed once, failed once"}[outcome]
            extra = f" Variant: {probe.variant_outcome}." if probe.variant_outcome else ""
            return f"{probe.id}: {text}.{extra} {err[:500]}".strip()

        tools = [StructuredTool.from_function(look), StructuredTool.from_function(explore), StructuredTool.from_function(try_check)]
        m, mw = role_stack("tester", settings, tracer, model_override=model, trace_role="tester",
                           model_call_limit=5 * budget + 20, tool_call_limit=8 * budget + 30)
        force = ForceChecks(wanted, lambda: {p.requirement_id for p in list(probes.values()) if p.id.startswith(f"T{tag}")},
                            lambda: looked["n"] >= look_cap)
        agent = create_agent(model=m, tools=tools, middleware=[DeadlineStop(time_up), force, *mw], system_prompt=TESTER_PROMPT.replace("{budget}", str(budget)),
                             response_format=ToolStrategy(TesterReport))
        brief = {"app": goal, "pages": pages, "pages_needing_ids": [r for r in dynamic if not r.startswith("/api")],
                 "api_routes": api,
                 "requirements": [{"id": e.id, "title": e.title, "statement": e.statement, "category": e.category} for e in group]}
        from .skills import guidance
        know_how = guidance(" ".join(f"{e.title} {e.statement}" for e in group), "tester", "testing")
        content = json.dumps(brief) + (f"\n\nHow to test apps like this (skills):\n{know_how}" if know_how else "")
        try:
            report = agent.invoke({"messages": [{"role": "user", "content": content}]},
                                  {"recursion_limit": 12 * budget + 60}).get("structured_response")
        except Exception as e:  # never lose finished checks because the agent fell over at the end
            tracer.write({"type": "tester_error", "role": "tester", "group": tag, "error": f"{type(e).__name__}: {str(e)[:300]}"})
            report = None
        if report is None or not getattr(report, "results", None):
            return fallback_results(group, probes, tag)
        return report.results

    groups = split_groups(requirements, group_size, max_groups)
    tags = [""] if len(groups) == 1 else [chr(ord("A") + i) for i in range(len(groups))]
    with cf.ThreadPoolExecutor(max_workers=len(groups)) as pool:
        parts = list(pool.map(test_group, groups, tags))
    combined = TesterReport(results=[r for part in parts for r in part])
    by_id = {e.id: e for e in requirements}
    failing = [r for r in combined.results if r.probe_id in probes and probes[r.probe_id].outcome == "fail"]
    if failing:
        review = reviewer or _review_failure_llm(settings, tracer, model)

        def judge(r: RequirementResult) -> tuple[RequirementResult, FailureReview]:
            pr = probes[r.probe_id]
            with browsers:
                snap = json.dumps(runner(stack, EXPLORE_JS % {"body": f"try {{\n{pr.body}\n}} catch (e) {{ watch('failed_with: ' + String(e && e.message || e).slice(0, 300), page); }}"},
                                         env=env, helpers=PROBE_PRELUDE + HELPERS_JS, timeout=150))[:9000]
            return r, review(by_id[r.requirement_id], pr, snap)

        with cf.ThreadPoolExecutor(max_workers=min(4, len(failing))) as pool:
            verdicts = list(pool.map(judge, failing))
        for r, v in verdicts:
            tracer.write({"type": "check_review", "role": "check-review", "probe": r.probe_id, "requirement": r.requirement_id,
                          "fault": v.fault, "reason": v.reason[:300]})
            if v.fault != "app":       # not proven to be the app's fault: don't lock it in; it's written again next run
                r.probe_id = None
                rejected[r.requirement_id] = v.reason
    out = freeze(project.harness, ledger, combined, probes, {e.id for e in requirements}, tracer=tracer)
    out.rejected = rejected
    return out


def _review_failure_llm(settings: Settings, tracer: Tracer, model: BaseChatModel | None):
    m, mw = role_stack("verifier", settings, tracer, model_override=model, trace_role="check-review")
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=REVIEW_PROMPT, response_format=ToolStrategy(FailureReview))

    def review(req: Entry, probe: "Probe", snapshot: str) -> FailureReview:
        msg = json.dumps({"requirement": f"{req.title}: {req.statement}", "check_expects": probe.expectation,
                          "check_code": probe.body[:6000], "error": probe.error[:800], "page_when_it_failed": snapshot[:6000]})
        return agent.invoke({"messages": [{"role": "user", "content": msg}]})["structured_response"]
    return review


OLD_EMAIL_LINE = '  const email = `${label}-${id}@example.test`;'
NEW_EMAIL_LINE = '  // labels like "Validation User" or an email made invalid addresses that sign-up rightly refused (F68)\n  const email = `${String(label).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 24) || "user"}-${id}@example.test`;'


OLD_PASSWORD_LINE = '  await (await firstVisible([page.locator(\'input[type="password"]\'), page.getByLabel(/password/i), page.getByTestId("password-input")])).fill(password);'
NEW_PASSWORD_LINE = '  // every password box, so a "Confirm password" field gets the same value (F87)\n  const pws = page.locator(\'input[type="password"]\');\n  const npw = await pws.count();\n  if (npw) { for (let i = 0; i < npw; i++) await pws.nth(i).fill(password); }\n  else await (await firstVisible([page.getByLabel(/password/i), page.getByTestId("password-input")])).fill(password);'
HELPER_FIXES = [(OLD_EMAIL_LINE, NEW_EMAIL_LINE), (OLD_PASSWORD_LINE, NEW_PASSWORD_LINE), ('  await page.goto("/sign-up");', '  await page.goto(new URL("/sign-up", process.env.APP_URL || "http://web:3000").toString());   // works in any browser context (F101)'), ('  await page.goto("/sign-in");', '  await page.goto(new URL("/sign-in", process.env.APP_URL || "http://web:3000").toString());')]


def migrate_helpers(harness: Path) -> int:
    """Checks embed the harness helpers when frozen. A helper bug fixed later is the harness's bug, not the
    check's: patch the embedded copy and re-record the hashes (F68). Returns files changed."""
    from .checks import record_hashes
    n = 0
    for d in (harness / "acceptance", harness / "hidden"):
        for f in d.rglob("*.spec.ts") if d.exists() else []:
            t = f.read_text()
            u = t
            for a, b in HELPER_FIXES:
                if a in u:
                    u = u.replace(a, b)
            if u != t:
                f.write_text(u)
                n += 1
    if n:
        record_hashes(harness)
    return n


def recheck_stuck_checks(harness: Path, ledger: Ledger, failing: list, evidence_root: Path, *, settings: Settings,
                         tracer: Tracer, reviewer=None) -> list[str]:
    """Frozen checks that keep failing after the builder changed the app get a second look (F67). The tester
    once froze checks that passed an email where the sign-up helper wants a name, and one that clicked the
    "Create an account" link text as if it were the button: no app change could ever make them pass. The reviewer
    sees the requirement, the check's code, the error and the page when it failed; checks judged wrong are retired
    (the tester writes a new one next verification). Returns the retired check ids."""
    from .checks import retire_checks
    review = reviewer or _review_failure_llm(settings, tracer, None)
    retired: list[str] = []
    for c in failing:
        if not c.id.startswith("UT-") or not c.ledger_id or c.ledger_id not in ledger.entries:
            continue
        spec = harness / "acceptance" / "spec" / f"{c.id.lower()}.spec.ts"
        if not spec.is_file():
            continue
        snap = ""
        for ctx in evidence_root.rglob("error-context.md"):
            if f"spec-{c.id.lower()}-" in str(ctx):
                snap = ctx.read_text()[:6000]
                break
        code = spec.read_text()
        probe = Probe(c.id, c.ledger_id, c.title, code[-6000:], False, "fail", (c.symptom or "")[:800])
        try:
            verdict = review(ledger.entries[c.ledger_id], probe, snap)
        except Exception as e:
            tracer.write({"type": "check_recheck", "role": "check-review", "check": c.id, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        tracer.write({"type": "check_recheck", "role": "check-review", "check": c.id, "requirement": c.ledger_id,
                      "fault": verdict.fault, "reason": verdict.reason[:400]})
        if verdict.fault == "check":
            ledger.unlink_check(c.ledger_id, c.id, by="check-review")
            retire_checks(harness, [c.id])
            retired.append(c.id)
    return retired


def freeze(harness: Path, ledger: Ledger, report: TesterReport, probes: dict[str, Probe], wanted: set[str],
           *, tracer: Tracer | None = None) -> TesterOutcome:
    """Turn reproducible probes into frozen, linked checks. The harness decides what reproduced."""
    out = TesterOutcome(probes=list(probes.values()))
    spec_dir, hidden_dir = harness / "acceptance" / "spec", harness / "hidden"
    spec_dir.mkdir(parents=True, exist_ok=True)
    taken = [int(m.group(1)) for p in spec_dir.glob("ut-*.spec.ts") if (m := re.match(r"ut-(\d+)\.spec\.ts", p.name))]
    numbers = itertools.count(max(taken, default=0) + 1)
    settled: set[str] = set()
    for r in report.results:
        if r.requirement_id not in wanted or r.requirement_id in settled:
            continue
        if r.cannot_test and not r.probe_id:
            out.untestable[r.requirement_id] = r.cannot_test[:300]
            settled.add(r.requirement_id)
            continue
        p = probes.get(r.probe_id or "")
        if p is None or p.requirement_id != r.requirement_id:
            continue
        if p.outcome == "flaky":
            out.flaky.append(r.requirement_id)
            settled.add(r.requirement_id)
            continue
        cid = f"UT-{next(numbers):02d}"
        (spec_dir / f"{cid.lower()}.spec.ts").write_text(spec_source(cid, p.expectation, p.body, ledger_line(ledger, p.requirement_id)))
        if p.variant_body.strip() and p.variant_outcome in ("pass", "fail"):
            hidden_dir.mkdir(parents=True, exist_ok=True)
            (hidden_dir / f"{cid.lower()}-h1.spec.ts").write_text(
                spec_source(f"{cid}-h1", f"{p.expectation} (with different data)", p.variant_body, ledger_line(ledger, p.requirement_id)))
        ledger.link_check(p.requirement_id, cid, negative=p.negative, by="tester")
        out.frozen.append({"check_id": cid, "requirement_id": p.requirement_id, "outcome": p.outcome, "expectation": p.expectation})
        settled.add(r.requirement_id)
    out.unreported = sorted(wanted - settled)
    if out.frozen:
        record_hashes(harness)
    if tracer is not None:
        tracer.write({"type": "tester_frozen", "role": "tester", "frozen": out.frozen, "untestable": out.untestable,
                      "flaky": out.flaky, "unreported": out.unreported})
    return out


def ledger_line(ledger: Ledger, entry_id: str) -> str:
    e = ledger.entries.get(entry_id)
    return f"{entry_id} {e.title}: {e.statement}" if e else entry_id


def spec_source(check_id: str, expectation: str, body: str, requirement: str) -> str:
    title = re.sub(r"[`\\\"]", "'", expectation)[:140]
    req = re.sub(r"\*/", "* /", requirement)[:400]
    return f"""/* Written by the spec-only tester from the approved requirement, run twice against a clean
   test environment before being frozen. Requirement: {req} */
{SPEC_PRELUDE}{HELPERS_JS}
test("[{check_id}] {title}", async ({{ page, context, browser }}) => {{
  test.setTimeout(90_000);
  const base = process.env.APP_URL || "http://web:3000";
  {body}
}});
"""
