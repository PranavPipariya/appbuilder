# How Lovable-class app builders work, and what we should become

Research note, 8 Dec 2026. Lovable is closed source, so it was studied through its official documentation. Four open-source builders in the same category were cloned and read at their latest commits. No code, prompts or text from them is copied into this repo. Lovable's leaked system prompts circulate on GitHub; they were deliberately **not** used.

## Bottom line

1. **Everyone has converged on the same product shape:** chat with plan/build modes, a live preview of the running app, automatic error fixing, version history, and one-click publish. We have the chat and planning, but almost none of the rest of the shape.
2. **Environments are the real architecture.** Each builder is defined by where the app runs:

   | Builder | Where the app runs |
   |---|---|
   | Bolt | the browser (WebContainers) |
   | Dyad | the user's machine (process or Docker), with an optional cloud sandbox |
   | Open Lovable, Fragments | cloud microVMs (Vercel Sandbox, E2B) |
   | Lovable | its own cloud: the preview is "staging", publishing snapshots it, and **drafts** get their own database |

3. **Nobody gates "done" on spec-level, user-journey tests.**
   - **Lovable** runs small rule tests before saying done. Browser testing happens when asked or while debugging.
   - **Dyad** is the closest: tests recorded from real use, an isolated test copy of the app, a separate database per test case. But tests are something the user opts into, not a gate.
   - **Our differentiator** is still this gate. What to fix is *how* we test, not *whether* we test.
4. **The benchmark that matters looks like ours should.** Dyad's internal app-builder benchmark scores each milestone as 60% customer-journey Playwright tests, 25% adversarial security probes and 15% LLM judge. It snapshots the database for each checkpoint, and it had to repair the same test races we hit (F26 and the serial-mode cascade).
5. **Recommendation:** rebuild around three pieces:
   - an **environment ladder**: build sandbox → clean test environment per task → preview deployment → production;
   - a **spec-only user-tester** whose evidence is the product's proof;
   - a **companion preview UI** with drafts, history and sharing.

   Then run a Dyad-style milestone benchmark as our end-to-end eval. Details in "What we should build" below.

## What was studied

| Source | Type | Licence | Snapshot |
|---|---|---|---|
| Lovable | closed; official docs at docs.lovable.dev (introduction, agent/plan mode, goal runs, testing, security, cloud, publish, preview toolbar, history, knowledge, drafts) | — | read 8 Dec 2026 |
| [Dyad](https://github.com/dyad-sh/dyad) | local desktop app (Electron), closest to Lovable | Apache-2.0, except `src/pro/` (FSL 1.1) | 7 Dec 2026 |
| [bolt.diy](https://github.com/stackblitz-labs/bolt.diy) | community fork of StackBlitz's open-sourced bolt.new | MIT | 4 Dec 2026 |
| [Open Lovable](https://github.com/firecrawl/open-lovable) | Firecrawl's example Lovable clone | MIT | 9 Oct 2026 |
| [Fragments](https://github.com/e2b-dev/fragments) | E2B's open "artifacts / v0" builder | Apache-2.0 | 13 Oct 2026 |

Dyad's `src/pro/` (its agent loop and test-assertion tools) is source-available under FSL; it was read to understand the design, not reused.

## Lovable (from its docs)

- **Stack.** New apps use TanStack Start (older ones React + Vite).
  - The backend is "Lovable Cloud", built on Supabase: Postgres, auth (email, OAuth, SAML/OIDC), storage, realtime, edge functions, built-in AI.
  - Users can bring their own Supabase instead. 100+ connectors.
- **Modes.**
  - **Chat** discusses and never edits.
  - **Plan** asks clarifying questions, then writes a structured plan (decisions and assumptions, data models, APIs, sequencing) to `.lovable/plan.md`, with Approve / Skip. Approving switches to Build.
  - **Build** implements and checks its work.
  - **`/goal`** keeps building for up to 10 hours without asking questions. How it decides the goal is met is not documented.
- **Checking its own work.**
  - "Try to fix" on errors. Build mode reads build errors, console output and network requests.
  - When a *rule* changes (price, limit, permission, date), it writes a small Vitest test and runs the covering tests before reporting done. Not for copy or styling.
  - Browser testing (clicks, forms, console and network capture) runs when asked or while investigating.
  - Pre-publish security checks (database access rules, vulnerable dependencies, a deeper code review). Critical findings can block publishing. The docs say the checks "can't guarantee that your app is secure".
- **Preview.**
  - A live app at desktop, tablet and mobile sizes.
  - Toolbar to select an element and describe a change, edit text inline, draw an annotation, or pin comment threads for teammates.
  - **View-only share links**, no account needed, expiring after 7 days on free plans.
  - The preview is described as staging; the published app is a snapshot that changes only on publish.
- **History.** Every change is a version, with diff, preview, bookmark and revert. **Revert restores code, not database data.**
- **Drafts** are the closest thing to environments:
  - a copy of the project with its own chat and preview;
  - on the built-in backend, usually **its own database with example data**;
  - secrets use live values; payments run in test mode;
  - accepting a draft applies schema changes to the live database immediately, with no backup;
  - idle drafts are deleted after 24 h.
- **Instructions.** Workspace, project and personal instructions (10k characters each) are always in context, plus `AGENTS.md` / `CLAUDE.md`.
- **Publish and code.**
  - One click to `*.lovable.app`, custom domains on paid plans.
  - Git sync to GitHub, GitLab or Bitbucket, plus code download and import from Bolt, v0, Replit and ZIP.

## The open-source builders

### Dyad (closest equivalent)
- **Product principles** (`PRODUCT.md`):
  - "never a dead end";
  - "translate, don't expose": no raw terminal or error dumps for non-developers;
  - one primary action per surface;
  - motion explains progress.

  This is the bar the user set for our UI.
- **Runtime modes.** The app runs as a **host process**, in **Docker**, or (Pro) in a **Vercel cloud sandbox** with a shareable link (`plans/cloud-sandboxes.md`).
  - A local proxy injects scripts into the preview iframe for element selection, visual edits and **console capture**.
- **Agent tools.** Its local agent uses real tool calls: `run_type_checks`, `run_build`, `run_tests`, `read_logs`, `execute_sql`, `planning_questionnaire`, `write_plan` / `exit_plan`, `write_app_blueprint`, code-explorer subagents, web search and fetch, `update_todos`.
- **Testing, the most relevant part:**
  - **Recorded tests.** The user records a flow in the preview, the steps become a Playwright test, and **plain-English assertions** become `await expect(...)` lines. The model may only use locators and text already present in the recording ("never invent text, URLs, counts, roles, or test ids").
  - **`run_tests`** runs Playwright **in an isolated copy of the app on its own port**, so the preview doesn't need to run. For managed Neon/Supabase apps, **database data and auth users are isolated per test case and per retry**, and each case seeds itself. "The dev server being down does not count as a fix attempt" (the same rule we added to escalation).
  - A test panel shows each result, and there is a failure-signature helper for spotting repeated failures.
- **Safety.** A shell-review policy plus "dangerous action guards":
  - destructive SQL;
  - malicious or nonexistent npm packages;
  - narrow code-injection patterns.

  These force a red consent banner even under auto-approve. Ordinary commands don't ask. That matches our change to stop mid-build approvals while keeping hard refusals.
- **Context.** It originally sent the whole codebase with every request (cheap and simple for small apps), with "smart context" filtering by a small model. It became more agentic later. Its architecture doc says why it held back: an agentic request can cost "a few dollars".

### bolt.diy (bolt.new)
- The app runs **in the browser** via StackBlitz WebContainers: Node compiled to WebAssembly, so no server or VM.
- The model emits `<boltArtifact>` / `<boltAction type="file|shell">` blocks that an action runner applies.
- Uncaught errors and failed actions in the preview raise an **"ask the AI to fix it" alert**: error capture becomes a one-click fix loop.
- Deploys to Netlify and Vercel, plus GitHub integration.
- Limits: browser-only runtime (no real Postgres or native binaries). This is why the field moved to cloud sandboxes for full-stack apps.

### Open Lovable (Firecrawl)
- **Cloud sandbox per project**, with Vercel Sandbox (default) or E2B behind one provider interface (`lib/sandbox/providers`).
- Runs Vite in the sandbox and **monitors the Vite logs** for errors.
- A `build-validator` classifies failures (missing package, syntax, timeout, not rendered) and retries with backoff; missing packages are auto-installed.
- **Edit-intent analysis** maps "change the header" to the files to touch (our `scope.py` does the same job with the ledger).
- Clones a website from a URL by scraping and extracting brand styles.

### Fragments (E2B)
- **Prebuilt sandbox templates per stack** (Next.js, Vue, Streamlit, Gradio) on E2B Firecracker **microVMs**: start-up is fast because the image is pre-baked.
- Each generation gets its own sandbox URL. "Publish" keeps that sandbox alive for up to 24 h behind a short link (`app/actions/publish.ts`): a shareable preview, not a deployment.

## Environments: what the field does

| | Bolt | Dyad | Open Lovable / Fragments | Lovable | **Us today** |
|---|---|---|---|---|---|
| Where the app runs | browser (WASM) | local process / Docker / cloud | cloud microVM | Lovable's cloud | local Docker (db, web, runner) |
| Preview | iframe | iframe via proxy, with console capture | sandbox URL | iframe, device sizes, edit toolbar | a localhost link printed in the terminal |
| Shareable preview | no | yes (cloud mode) | yes | yes (view-only, expiring) | no |
| Isolated test copy | no | **yes** (own port; database per test case) | no | not documented | no: tests hit the dev server and its dirty database |
| Parallel workspaces | — | — | one sandbox each | **drafts** with their own database | no |
| Staging vs live | — | — | — | the preview *is* staging; publish = snapshot | deploy flow written (preview on its own Neon branch), never run |
| Undo | git | versions | — | versions; data not restored | `/undo` (git revert), data not restored |

**Takeaways:**
1. A full-stack builder needs a real server sandbox; the browser isn't enough.
2. Previews must be shareable.
3. Tests belong in an isolated copy with fresh data for each case.
4. Parallel work means drafts, each with its own database.
5. Nobody restores data on revert; everyone says so.

## Verification and evals: what the field does

**In the product:**

| Builder | How it checks its work |
|---|---|
| Lovable | rule-level unit tests before "done"; browser testing on demand; pre-publish security scan |
| Dyad | user-recorded journey tests and plain-English assertions, run in isolation; typecheck and build tools; dangerous-action guards |
| Bolt / Open Lovable | error capture plus a fix loop |

None of them makes a whole-spec, user-journey test suite a precondition for "done". That is the gap we target.

**In evaluation** (Dyad's app-builder benchmark, `benchmarks/app-builder/`):
- 3 apps × 3 sequential milestone prompts. Each milestone is a checkpoint (git tag plus a database snapshot via `CREATE DATABASE … TEMPLATE`, cloned for every scoring attempt).
- **Score = 60% customer-journey Playwright tests + 25% adversarial security probes + 15% LLM judge.**
- Cost from exact token counts, plus wall-clock time per milestone. Spend guards per cell and globally. Every run stamped with pinned prompts, template, catalog and prices.
- **Disclosed bias:** prompts pin a UI contract (test ids) "deliberately", which favors instruction-following. Our contract had the same effect.
- **Their audit** fixed harness defects, not model output:
  - races from navigating before a save finished;
  - checks requiring test ids the prompt never asked for;
  - menus that must be opened before counting items.

  Same lessons as our F26 and the serial-mode cascade: **the tester must be tested.**

**Industry references** for the same shape: SWE-bench (hidden fail-to-pass / pass-to-pass tests in Docker), τ-bench (simulated user with a hidden goal, graded on final database state, reported as pass^k), WebArena / OSWorld (real environment, check final state).

## Where we stand

**Ahead of the field:**
- Intent work: the behavior test decides which questions to ask; choices and assumptions shown on an editable card.
- A done gate built on checks the builder can't edit, plus hidden variants.
- An independent decision report with per-item revert.
- Explorer probes that must reproduce twice before they count.

**Behind:**
- **No preview UI:** a link in the terminal versus a live, device-sized, editable, shareable preview.
- **No drafts or parallel workspaces.**
- **No one-click publish yet:** our deploy has never run for real.
- **No "fix this error" loop from the preview.**
- **Testing in the wrong place:** against the dev server and its dirty database, with tests written before the UI existed, coupled to a frozen contract. This cost us the reading-list escalation and most of the 27-minute book-club build.

## What we should build

**1. An environment ladder**, each rung immutable and identified by a commit:

| Rung | What it is | Who uses it |
|---|---|---|
| Build sandbox | today's dev container; fast and mutable | the builder; quick checks for each subtask |
| Test environment, per task | production build of one commit, **fresh database migrated from zero**, separate tester container (browser plus read-only database view) | the user-tester; its verdict is the gate |
| Preview deployment | same commit on Vercel or Fly plus a Neon branch; **shareable link** | the user and their teammates; the frozen tests rerun |
| Production | promoted from a passing preview after approval | smoke tests plus monitoring |

Locally this is Docker. Cloud sandboxes (Vercel Sandbox, E2B) are the path to parallel drafts and a hosted product, behind one provider interface as Open Lovable does.

**2. A spec-only user-tester instead of contract-driven tests.**
- **Input:** the approved spec in plain words, plus the running test environment. No code, no builder summary, no test ids.
- **Method:** it drives the app like a person, including an adversarial second user and direct API calls while signed out. It writes each journey as a Playwright test using visible text and roles; Dyad's rule "never invent locators" applies.
- **Proof:** every requirement gets a verdict with evidence (screenshot, database row, response). Results that reproduce twice are frozen as regression tests the builder can't edit.
- **Contract:** becomes optional hints, not required ids.

**3. A companion preview UI**, beside the terminal or replacing it:
- the live app in an iframe with device sizes;
- the per-requirement test results with evidence;
- version history with revert;
- a share link;
- a "fix this" action on any captured console or server error.

This goes past the brief's "inline terminal" lock and needs the user's decision.

**4. An end-to-end eval shaped like Dyad's benchmark and τ-bench:**
- a simulated user with a hidden brief drives the product through 2–3 milestones;
- the user-tester grades the result against the hidden brief in a clean environment;
- report journey pass rate, security probes, an advisory judge, pass^k, $ and minutes;
- plus **the rate at which we said "done" while the hidden tests failed**.

**Order and cost:**

| Step | Builds on | Model spend to validate |
|---|---|---|
| 1. Test environment per task + user-tester (replaces the verifier_author path) | explorer, reproduce-twice, the import baseline freezer | ~$0.5 (2 builds) |
| 2. Bug campaign rerun against the user-tester (catch rate, false alarms) | `evals_bugs` | ~$0.2 |
| 3. Preview deployment rung + share link | `deploy/` (needs `VERCEL_TOKEN`, `NEON_API_KEY`) | $0 model; provider free tiers |
| 4. Companion preview UI | the live state already in `ui_live.py` | $0 |
| 5. End-to-end milestone eval on the holdout set, k = 2 | steps 1–2 | ~$5–10 |

## Decisions for the user
1. Replace contract-first checks with the spec-only user-tester (recommended).
2. Allow a companion preview UI beyond the inline terminal (recommended; it's where most of Lovable's feel comes from).
3. Provide `VERCEL_TOKEN` + `NEON_API_KEY` for the preview rung, and add a card in Vercel to unlock AI Gateway credit for evals.
