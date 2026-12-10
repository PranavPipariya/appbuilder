# How appbuilder works (current design, 9 Dec 2026)

A terminal app builder in the spirit of Lovable/Bolt, built on the **deepagents** Python SDK.
You describe an app in plain words; it plans with you, builds a full-stack Next.js app inside
Docker, proves it works the way a user would use it, shows it to you locally, and deploys it to
Vercel when you ask.

This document describes the system as it is now, end to end, in technical detail. Finding numbers
(`F47`, `F62`, …) refer to `docs/phase0-findings.md`, where each design decision's evidence lives.

---

## 1. The idea in one paragraph

Models are good at two things here: **writing code** and **using an app like a person would**.
They are bad at **deciding what to do next** over a long session (they wander, loop, skip steps,
write their own tests, quit mid-thought). So the harness owns every decision about *order*, and
models only do the work inside each step:

```
you ──► Plan mode (questions → plan card → approve)
              │  harness-driven; the ledger records what you approved
              ▼
        ┌──────────────── harness-run loop (plain Python, no model decides order) ────────────────┐
        │  builder (Sonnet 5) writes slice ──► quick tester check ──► final prod TestEnv check    │
        │        ▲                                   │                                            │
        │        └──── exact failures ◄──── fail ────┘──── pass ──► "your app is ready"           │
        └────────────────────────────────────────────────────────────────────────────────────────┘
              ▼
        /deploy ──► gate ──► migrations ──► Vercel production ──► live smoke test ──► public link
```

---

## 2. What runs where

### 2.1 Host (your Mac)

- `uv run appbuilder new <name>` / `resume <name>` / `list` / `import <path>` (`cli.py`).
- One Python process: the terminal UI (`ui.py`, `ui_live.py`), the harness, every model call.
- The **OpenRouter key** lives only in this process's memory (`config.load_openrouter_key`). It is
  never put in `os.environ`; every subprocess gets `clean_env()`. No container ever sees it.
- Deploy credentials live in `~/.appbuilder/deploy.env` (`DATABASE_URL`, optional
  `NEON_API_KEY`, `VERCEL_TOKEN`, `FLY_API_TOKEN`), read by the harness only and passed only to
  provider CLIs. Values are redacted everywhere (`redact.py`); names stay visible.

### 2.2 Project workspace: `~/appbuilder-projects/<slug>/`

| Path | What it is |
|---|---|
| `app/` | The generated Next.js app. Its own git repo: one commit per turn (`/undo` = `git revert`). The only thing bind-mounted into a container. |
| `compose.yaml` | The project's Docker stack, rendered from `template/compose.yaml`. |
| `.harness/project.json` | Name, slug, dev port, turn counter, enabled kits, deploy target. |
| `.harness/secrets.env` | Per-project secrets (`BETTER_AUTH_SECRET`), mode 600. |
| `.harness/intent/` | The ledger: `events.jsonl` (append-only) + `ledger.json` (snapshot, must equal a replay). |
| `.harness/acceptance/` | Frozen checks (`spec/ut-NN.spec.ts`), `hashes.json` manifest, `untestable.json`, `accepted_unchecked.json`, legacy `contract.json`. |
| `.harness/hidden/` | Hidden variants of checks (same behavior, different data); the builder never reads these. |
| `.harness/runs/<run>/` | `trace.jsonl` (every model/tool call, cost, latency), `verify/` (layer logs, Playwright report, evidence), `exec/` (full command logs). |
| `.harness/runs/latest_verdict.json`, `latest_run_report.json` | The last verification result. |
| `.harness/memory/AGENTS.md` | Project conventions + a generated map of the starter template, read by the builder. |
| `.harness/deploy/journal.jsonl` | Idempotent journal of every deploy side effect. |
| `.harness/checkpoints.sqlite` | LangGraph checkpoints (conversation state, interrupts). |

### 2.3 Docker stack (one project at a time; OrbStack on an 8 GB Mac)

Images are built from `template/docker/*` and tagged with a content hash of the Dockerfiles +
lockfile (`stack.template_version`), so they rebuild only when the template changes.

| Service | Image | Role | Limits |
|---|---|---|---|
| `db` | postgres:18-alpine | Dev database. Init script creates the read-only `verifier_ro` role. | 256 MB, 128 pids |
| `web` | `appbuilder-app` (Node 26, pnpm 12.26) | `pnpm db:migrate && pnpm dev` with `./app` bind-mounted; `node_modules` in a volume. The builder's commands run here. | 1.5 GB, 4 CPU, 512 pids |
| `runner` | `appbuilder-runner` (Playwright 1.65.2, Ubuntu 24.04) | The verifier's browser. Scripts are copied in per run, nothing mounted. | 1 GB, 2 CPU, **2048 pids** (threads count; F58) |
| `checkweb` | created per verification | The **clean test environment** (§5.2): a production build of a snapshot on a fresh DB, alias `checkweb`. Torn down after each run. | — |
| `s3`, `mailpit`, `stripe` | compose profiles | Only when a kit is on (uploads, email, payments). | — |

Every bring-up asserts that only `./app` is bind-mounted and no harness secret is in any container
env (`stack.py`).

### 2.4 The stack the apps use (fixed: Next.js only)

Next.js 16.5 (App Router, Turbopack, Cache Components, `proxy.ts`), React 19, TypeScript,
Tailwind 4, Drizzle ORM + Postgres 18, Better Auth 1.7 (email/password), Zod 4, pnpm 12 on
Node 26. The starter app (`template/app`) already has working sign-up/sign-in, session helpers
(`requireUserId()` / `getSession()`), a template "notes" example the builder replaces, and
migrations. Better Auth trusts Vercel URLs automatically and honours `AUTH_RATE_LIMIT=off` (used
only in the test environment).

---

## 3. Models (`config.py`, `models.py`)

All calls go through OpenRouter (`ChatOpenRouter`), per role:

| Role | Model | Fallback | Why |
|---|---|---|---|
| builder | **Sonnet 5**; **Opus 5** only when you answer `k` to "keep trying with a stronger model" | Opus 5 | Cost: ~40% of Opus per call. Never switches up by itself (F90). |
| intent (planning), chat answers | DeepSeek V4 Flash | V4.1 Flash | Cheap and fast; the chat model no longer drives the build. |
| tester, explorer, decision report | Sonnet 5 | Opus 5 | High-volume work. |
| verifier role: failure review, stuck-check review, plan consistency | **Opus 5** | Sonnet 5 | Every call that decides a verdict. |
| judge (screenshots) | Gemini 3.6 Flash | Haiku 5.5 | Advisory only. |

Opus/Sonnet **5.5** and Fable 5.2 reject forced `tool_choice`, which structured answers rely on
(F44), so the 5 generation is used. Independence comes from context isolation (the tester and
reviewers see only the plan, the check and the running page, never the builder's code or reasoning)
and model separation on verdict-deciding calls (Opus 5 reviews failures, stuck checks, and plans).

**Per-role reliability stack** (outermost first): Trace → BudgetGuard → ModelCallLimit /
ToolCallLimit → ModelRetry (3 tries, backoff) → ModelFallback → ModelRefusal → CacheBreakpoints →
ToolError. Every call has a **120 s timeout** (`ModelSettings.timeout_s`); a timed-out call goes to
the fallback model (F65). `ModelBoost` can swap a role's model mid-run via `request.override`
(unused by default now that the builder is already on the strongest model).

**Budget**: `$8` per build turn (`budget_cap_usd`); hitting it pauses with "type a new cap".
Cost comes from OpenRouter's `cost` (or `upstream_inference_cost` for BYOK routes).

---

## 4. Planning: what you actually want (`intent.py`, `plancard.py`, `skills/`)

1. **Profile** (first run): developer / product builder / custom note; changes the tone only.
2. **Draft**: the intent model writes an `IntentDraft`: stated requirements, candidate questions
   (each option carries the acceptance criteria it implies), assumptions, opt-in extras, 2–3 design
   directions, "like X" reference expansion, required API keys. Relevant **skill files** are fed in
   (`skills/<name>/SKILL.md`, sections Planning / Building / Testing): realtime-multiplayer,
   sharing-and-invites, accounts-and-privacy, lists-and-records, spec-writing, stack-limits (e.g.
   no promises of WebSockets the stack can't host).
3. **Behavior test** (different model family): only questions whose answers lead to
   distinguishable behavior are asked; the rest become visible, editable assumptions.
   Irreversible questions first.
4. **Questions one at a time**, the recommended answer marked (Enter takes it).
5. **Consistency check** (Opus): the plan items are checked against each other; conflicts are
   resolved by a harness-enforced priority (your answers > stated > choices > assumptions) and
   shown under "Made consistent".
6. **Plan card**: What you'll get · Decided for you · Assumed · Made consistent. You approve or
   change things. Plan mode never times out.
7. `apply_plan` writes the **ledger**: each requirement an entry `I-NN` (title, statement,
   category, status approved/rejected/deferred). Only the harness changes statuses.

Later turns: `_scope_edit` classifies a message. A new feature goes back through Plan mode; an edit
gets a one-line echo of how it was understood, an edit scope (`ScopeGuard` limits which files the
builder may touch), and a correction updates the requirement and retires its old checks.

---

## 5. Building and verifying: build as you go (`loop.py`, F95)

Since the redesign the harness builds the plan in **slices** and checks each one as it lands, instead of
building everything and then verifying everything. Models never decide the order.

**Core vs details** (`ledger.core_ids`): core = what the user stated (minus the design direction) plus one
privacy requirement. Everything else (defaults, empty states, validation copy, layout, design) is a *detail*:
built, listed as "built" in the plan, never separately proven. A 3-sentence idea gives ~4-8 core requirements.

```
core requirements ──► 2-5 slices in build order (one Flash call; plain grouping if it fails)
for each slice, in ONE builder memory (old tool output trimmed past 60k tokens):
    builder builds the slice (slice 1 also sets up tables/layout/design for the whole plan)
    tester (quick mode) writes a check per requirement and runs it ONCE against the dev server
        (a failure is confirmed by a second run; nothing is rebuilt) → frozen as UT-NN
    failing? same symptom on ≥2 checks → Opus reviews the checks first (wrong checks are retired)
             otherwise the builder fixes it right away, at most 2 tries, then the loop moves on
    screen: ◆ slice 2/4 · Add and list notes  →  ✓ Add and list notes · 2 check(s) pass
final pass: clean production build + boot + signed-out API sweep + every check once (+ the tester for any
            core requirement still without a check); one fix try if something real fails
result: "N of M core features proven · K details built"; open items listed; never asks k/d, never loops
```

Deploy is always available; unproven or failing items are listed by the gate (§6). `build_mode: "classic"`
in `~/.appbuilder/settings.json` restores the old loop (build all → full verification rounds); the git tag
`pre-redesign` is the state before this change.

**Measured** (`appbuilder smoke`, private notes app, all models on DeepSeek Flash): 4 slices built and checked
in 4m54s, final pass 33 s, **5m27s total, $0.135**. The same kind of app took 20-30 minutes and $3-5 before.

### Testing the harness itself (fast, cheap)

1. **Loop tests with stand-ins** (`tests/test_loop.py`): every loop scenario (clean, fix, stuck slice,
   same-symptom review, no credit, final fix, broken production build, edit turn) in 0.02 s, $0.
2. **`uv run appbuilder smoke [--deploy]`**: a tiny app end to end through the real Docker stack (and Neon +
   Vercel with `--deploy`), every model on DeepSeek Flash (`APPBUILDER_CHEAP=1`). Tests wiring, not quality:
   ~5 minutes, ~$0.15. Prints time, cost, outcome and a screen log.
3. One real run (real models, fresh prompt) per milestone, for quality.

### 5.1 The builder (`builder.py`, `sandbox.py`, `guards.py`)

An isolated agent (`create_agent` from the builder spec) with:

- **Files**: deepagents `FilesystemMiddleware` over a `CompositeBackend`: `/app/` (the bind mount,
  read/write), `/memory/` (AGENTS.md), `/skills/` (read-only), `/acceptance/` (read-only). Paths
  with a real `..` are refused (F48). Edits need a prior read of the current file (stale-read
  protection).
- **Commands** via `execute`, run inside the `web` container under a policy
  (`sandbox.classify`): refused are long-lived processes (the supervisor owns `pnpm dev`), git
  writes, writes/cd outside `/app`, broad `rm`, and **test tooling or system packages**
  (`apt-get`, `playwright install/test`, adding `@playwright/test`/vitest/jest/cypress; F60).
  Everything else runs: the container holds no secrets, so there is nothing to approve.
  Output is shaped (errors deduplicated, full log saved); exit codes are parsed past deepagents'
  own suffix (F63).
- **Service tools**: `services_status`, `services_logs`, `services_restart`, `preview_url` (answers
  only after the boot gate passes).
- **Guards**: `ResourceLocks` (same-file edits serialize; builds are exclusive), `LoopGuard`
  (identical call + result + unchanged workspace → refused; after 3 refusals the turn ends with
  "STUCK:"), `PostEditCheck` (background, coalesced typecheck; findings ride along with the next
  tool result; F51), `LedgerInjection` (the current requirements trail every model call),
  `SkillsMiddleware`, `MemoryMiddleware` (AGENTS.md incl. the template map), optional `ScopeGuard`.
- **Prompt rules that matter**: start writing immediately (the template map means no re-reading);
  every table has `owner_id`; owner comes from the session, never input; every data operation also
  exists under `/api/...` with 401/403/404; change `schema.ts` then `pnpm db:generate` +
  `db:migrate`, never hand-written SQL; `<Suspense>` around dynamic server components;
  accessible labels + `data-testid`; **never rename working UI text, labels or test ids that
  checks use** (F64); don't write tests.

### 5.2 Verification layers (`checks.VerificationRunner.run`, used by the final pass)

Each run writes `.harness/runs/<run>/verify/`. Layers, in order:

0. **Housekeeping**: auto-link checks named after requirements; migrate harness helper fixes into
   already-frozen checks and re-record hashes (F68).
1. **Hashes**: frozen checks must match `hashes.json` (nobody edits a check to pass it).
2. **Static**: typecheck (exit 137 → retried in a one-off container), lint, **migrations**
   (`drizzle-kit check`, scratch-DB dry run, every SQL file registered in the journal, every
   schema table created by some migration; F54), then the **build step**: the clean test env.
   - `testenv.TestEnv`: snapshot of the working tree (`git ls-files -co`), fresh database
     `check_<hex>` with `verifier_ro` grants, `pnpm db:migrate && pnpm build && pnpm start` in a
     `checkweb` container on the project network, `BETTER_AUTH_URL=http://checkweb:3000`,
     `AUTH_RATE_LIMIT=off`.
3. **Boot / runtime**: every route returns non-5xx; a browser pass collects console errors, page
   errors, failed requests and secrets in URLs; Potemkin probes (UI that pretends).
   **Signed-out API sweep**: every mutating handler under `src/app/api` is called signed out with
   a made-up id and must refuse.
   **Fail fast**: if static, boot or the sweep failed, the tester is skipped (the app isn't ready
   to be tested; F52). A quick re-run of last time's failing checks against the dev server comes
   first when there were failures (never counts as a pass).
4. **Spec-only tester** (`tester.run_spec_tester`) for requirements with no check yet (§5.3).
5. **Regression suite**: every frozen check (Playwright, against `checkweb`), plus hidden variants
   (symptoms only reach the builder).
6. **Stub & leftover scan**: TODOs, placeholder text, template leftovers.
7. **Coverage**: every approved requirement needs ≥1 linked passing check, unless the user accepted
   it as unchecked (`accepted_unchecked.json`, keyed to the exact statement) or deferred it.

The **verdict** comes from the report, not a model (`harness_verifier`, a model-free LangGraph
graph; F50). Overall pass = hashes, static, boot, regression, hidden, coverage, stub scan and
Potemkin all green. Timed-out checks report the element they were waiting for (F66).

### 5.3 The spec-only tester (`tester.py`)

Sees only: the app's goal, page list, API routes, and the approved requirements in plain words
(plus testing know-how from skills). Never the code, the builder's summary, test ids or old checks.

- Tools: `look(route, signed_in)` (visible elements), `explore(steps)` (run steps once, see pages;
  never frozen), `try_check(requirement, expectation, body, negative, variant_body)`.
- Helpers injected into every check: `signUp(page, label)` (any label becomes a valid unique
  email; F68), `signIn`, `firstVisible`, `dbQuery` (read-only role), `expectTrue`.
- **The harness decides what reproduced**: each check runs twice in parallel (and its variant
  twice). Pass twice / fail twice → frozen as `UT-NN`, linked to the requirement, hashed. Once
  each → flaky, retried next run.
- **Failure review before freezing** (Opus): a failing check is shown with the requirement, its
  code, the error and the page snapshot. "check" → not frozen (sent back); "app" → frozen as a
  real failure.
- Requirements split into up to 4 groups tested in parallel; browsers shared via a semaphore of 3.
- Hard limits: 4-minute deadline; looks + explores share a budget of `2×requirements+4`; check
  budget `2×group+4`. A harness middleware (`DeadlineStop`) ends a group that keeps going past
  the deadline or after 3 "stop" replies (budget spent, browser down); its finished checks are
  kept (`fallback_results`; F56–F58). A dead test browser is reported as infrastructure, not app
  failure.
- "Can't be checked from outside" → `untestable.json` + a ledger conflict → you decide (§5).
- Script timeouts kill node + Chromium **inside** the runner (`timeout -k 5`), so browsers can't
  leak and fill the pids limit (F58).

### 5.4 After green

Optional light exploring pass (`explorer.py`, never sees the requirements; finds unlisted bugs,
probes count only if they fail the same way twice) and an advisory screenshot judge. A decision
report (`review.py`) lists unrequested changes (each revertable with `/revert N`), stubs and
implementation decisions. The turn is committed to `app/`'s git.

---

## 6. Deployment (`deploy/flow.py`, `deploy/targets.py`, `deploy/journal.py`)

`/deploy` in a session. Two modes, chosen by what's in `~/.appbuilder/deploy.env`:

### 6.1 Fixed database mode (what you have: `DATABASE_URL`, no `NEON_API_KEY`)

1. **Operational card** (first deploy only): target (`vercel` / `fly`, irreversible, waits for you),
   custom domain (Enter for none), secrets by name, migration count, the privacy rule.
2. **Preflight**: `vercel --version` must be ≥ 47.2.2 (Vercel's API rejects older CLIs mid-upload;
   F71), `vercel whoami` must show an account (your `vercel login` session, or `VERCEL_TOKEN`).
3. **Database ownership**: `~/.appbuilder/deploy-db-owner` records which app owns the database;
   a second app is refused (two apps on one DB would clash). Currently owned by `habits2`.
4. **Pre-deploy gate**: latest verification passed **at HEAD**; security evidence present and
   green (negative checks, or passing checks on privacy/security requirements; F70); no `.env` or
   secret-shaped strings in tracked files.
5. **Approval** `[y/N]`: env var names (never values), the database, migrations, what's
   irreversible.
6. **Migrations** on your database (`drizzle-kit migrate` in a throwaway container).
7. **Vercel production**: `vercel link`, set env (`DATABASE_URL` pooled, `BETTER_AUTH_SECRET`,
   `ENABLE_EXPERIMENTAL_COREPACK=1` so Vercel honours `packageManager: pnpm@12`; F55),
   `vercel deploy --yes --prod`.
8. **Public link**: `vercel inspect` aliases, polled up to 45 s until one answers without Vercel's
   login wall (team-scoped `*-projects.vercel.app` aliases are protected; F72).
9. **Smoke test** on the live URL from the runner: pages load, signed-out API refuses (401), a
   synthetic user signs up; then synthetic users are deleted from production.
10. Optional custom domain: DNS records shown, polled for DNS + TLS, smoke again.

### 6.2 Neon API mode (`NEON_API_KEY` set; now the default here)

Works for any project:

1. Card + preflight as above.
2. **Gate**: hard stops are a failing production build/boot, broken check integrity, a failing security check
   or committed secrets. Unproven or failing requirements are **warnings**: listed, then "Deploy anyway? [y/N]"
   (publish an unfinished app on purpose, like Lovable; F80).
3. **App branch** `app-<slug>` in `NEON_PROJECT_ID` (found or created). A new branch is a copy of its
   parent, so it is **emptied first** (public + drizzle schemas dropped) so apps never share tables (F79).
4. **Migration dry run** on a throwaway branch `migrate-<sha7>[-n]`, then deleted.
5. **Preview**: branch `preview-<sha7>[-n]`, migrated; Vercel preview with env set non-interactively
   (`vercel env add NAME --environment preview --yes --force --sensitive`, value on stdin) and **verified with
   `vercel env ls`** before deploying (CLI 68 used to exit 0 having added nothing; F82). Vercel puts previews
   behind its login; that is detected (302 to SSO) and reported as "not smoke-tested", not as a failure (F81).
6. **Approval** `[y/N]` with the preview's verdict. No → preview removed (`vercel remove <url> --confirm-name
   <url> --safe`; agents can't use `--yes` any more, F86) and its branch deleted.
7. **Production**: migrations on the app branch, `vercel deploy --prod`, public alias found (any alias that
   isn't behind Vercel's login, polled up to 90 s; F85), smoke test, synthetic users deleted, preview and its
   branch torn down.

Retries at the same commit get fresh throwaway/preview resources (`#2`, `-2` suffixes); a commit already in
production is reported (link re-checked, smoke-tested), never redeployed (F84).

**Proven end to end**: the shopping app (https://shopping-nu-one.vercel.app) went through every step above
on 9 Dec 2026; Neon now holds only `production`, `app-habits2`, `app-shopping`.

### 6.3 Journal

Every side effect (provision, migrate, deploy, DNS, teardown) is written with an idempotency key
before it runs and marked done/failed after. A done key returns its recorded result (never deploy
twice); a key left "started" by a crash is never retried blindly.

Fly.io is implemented behind the same interface but has not been exercised (no account).

---

## 7. The terminal experience (`ui.py`, `ui_live.py`)

- opencode-style colours (accent `#fab283`, blue `#5c9cf5`, ok `#7fd88f`, warn `#f5a742`,
  bad `#e06c75`, panel `#141414`).
- A live panel pinned above the input: step tracker (Plan → Build → Verify → Review), who is
  working and on what, metrics; the input stays active (typing steers the current run, Esc stops).
- Scrollback "story": files written/edited in batches, `✓ typecheck` / `↻ … · fixing` with the
  first real error line, verification layers as they finish, "◆ your plan 15 of 16 proven".
- "◆ watch it come together http://localhost:PORT" as soon as building starts (dev server
  hot-reloads); a finish card with checks, files, time, cost and the plan's proven/unproven rows.
- Commands: `/status /preview /intent /checks /undo /cost /profile /settings /plan /decisions
  /revert N /explore /judge /deploy /verbose /quit`.

---

## 8. Safety and isolation, in one place

- OpenRouter key: host process memory only; scrubbed env for every subprocess; asserted absent from
  every container.
- Deploy keys: `~/.appbuilder/deploy.env`, provider CLIs only; values redacted from traces and UI.
- Only `app/` is mounted; `.harness/` (ledger, checks, hashes) is unreachable from containers, and
  checks are hash-locked, so the builder can't edit a check to pass it.
- The builder's command policy refuses escapes (paths outside `/app`, git writes, long-lived
  processes, test tooling); the container is the sandbox.
- The tester's database access is the read-only `verifier_ro` role.
- Production changes always wait for your `y`.

---

## 9. Where things stand (honest)

- **Proven end to end:** habit tracker (`habits2-mu.vercel.app`), shopping list (`shopping-nu-one.vercel.app`),
  and grocery list (`tomatoes-five.vercel.app`) deployed to Vercel + Neon, plus automated end-to-end
  smoke + deploy verification (`uv run appbuilder smoke --deploy`).
- **Costs (measured on Sonnet 5 builder/tester + Opus 5 reviewers + Flash planner):** a full slice-mode
  build is ~$1.6–2.6; a follow-up edit turn is ~$0.35–0.75; `appbuilder smoke` on Flash is ~$0.10.
- **Known rough edges**
  - Speed depends on the machine: on an 8 GB Mac under swap pressure model calls and test builds
    slow down sharply. Close heavy apps before a build.
  - The tester can't test multi-day rules (time travel); those come to you as accept/defer.
  - A frozen check can still be wrong in a way the re-review misses ("unsure"); after two rounds
    without progress you are asked.
  - Leftover files from an early DeepSeek run (`/app/e2e`, `playwright.config.ts`) remain in the
    habit tracker; harmless, but should be removed in a follow-up turn.
  - Vercel CLI warns that `engines.node: ">=26"` isn't a recognised Vercel version string; the
    deploy works regardless.
- **Costs** (Opus builder): a verified fix turn ~$0.5; a full build ~$3–8 depending on rounds.

## 10. Map of the code

| File | What it owns |
|---|---|
| `cli.py` | `new`, `resume`, `list`, `import` |
| `ui.py` | Session, plan turn, harness-run loop (`_pipeline`), interrupts, commands |
| `ui_live.py` | Live panel, story, plan card rendering, finish card |
| `intent.py`, `plancard.py`, `skills/` | Planning, questions, consistency check, plan card, skills |
| `ledger.py` | Requirements, typed operations, event log |
| `orchestrator.py` | Chat agent, subagent wiring, `OnlyOurSubagents`, `BuildFirst` |
| `builder.py`, `sandbox.py`, `guards.py` | Builder agent, command policy, loop/locks/typecheck guards |
| `supervise.py`, `stack.py`, `kits.py` | Dev server supervision, boot gate, Docker stack, feature kits |
| `checks.py`, `testenv.py`, `tester.py`, `runnerjs.py` | Verification layers, clean env, spec tester, browser scripts |
| `verifier.py`, `escalate.py`, `review.py`, `explorer.py` | Verdicts, escalation, decision report, explorer/judge |
| `models.py`, `trace.py`, `config.py`, `redact.py` | Models, reliability stack, tracing, budget, settings, redaction |
| `deploy/flow.py`, `deploy/targets.py`, `deploy/journal.py` | Deploy flow, Vercel/Fly/Neon, idempotent journal |
| `evals_*.py` | Intent evals, seeded-bug campaign, claim–evidence gap |
