# Build Your Own App Builder — Part 1 Design Brief

> **Who this is for:** the engineering agent who will build this harness. You're trusted. This document covers what we're building, how it should work, why each decision was made, and the research behind it. Decisions marked **locked** were made with the user. Anything marked **your call** is yours. Where the doc is silent, use your judgment and tell the user what you chose.

---

## 0. The problem statement (verbatim)

```text
New joinee warmup
Build your own app builder
>Part 1due Fri, Nov 27
Build a Lovable/Bolt clone: a harness on top of pi (TypeScript) or deepagents (Python).
You chat with it in the terminal and ask for a full-stack web app. It builds the app, lets you preview it locally, and pushes it to production when you ask.
Every other decision is yours.
What we care about

* Intent: how your harness works out what the user actually wants from what they typed.
* Verification: how well your harness checks that what it built actually works.

We'll have a short discussion with you every day.
```

**Context:**
- The "due Fri, Nov 27" date applied to an earlier cohort. This work started on **7 Dec 2026**, so ignore the date.
- A Part 2 comes later. It is **out of scope**: don't design for it.
- Reviewers hold a short discussion every day, so each day should produce something you can show and explain.

---

## 1. How we read the brief

1. **It's sparse on purpose.** It fixes the product category, the base framework, the medium (terminal), and the lifecycle (build → local preview → production on request). Everything else is a judgment call you'll defend in the daily discussions. Only two things are scored.
2. **What's *not* scored matters too.** Generated-app aesthetics, stack, speed, cost and feature count aren't the evaluation axis. They're decisions to defend. The scoring narrows to the two problems that separate a real app builder from a demo. Most Lovable and Bolt clones fail at exactly those two: they build something plausible from a vague prompt, and they call it done once it compiles.
3. **"Harness" means mechanisms.** "The model works out what you meant" isn't an answer. "The harness records X, enforces Y, and won't proceed until Z" is.
4. **Intent.** "Works out" means active inference. "Actually wants" is contrasted with "typed", and that gap has parts: underspecification, unstated-but-obvious expectations, references to other apps ("like Notion"), intent that changes across turns (including *what not to touch*), intent getting lost during long autonomous runs, and operational intent (what "push to production" implies).
5. **Verification.** "How well" means degree, which requires evidence and measurement. "Actually works" is contrasted with *looks like it works*, *compiles*, and *the agent said so*.
6. **The two are one loop.** Without captured intent, verification can only check "it runs", not "it's the right app". Intent nobody can check is just a vibe. Intent should compile into checkable criteria, and verification should catch intent drift (silent scope cuts, unrequested changes).
7. **It's largely harness optimisation.** The scored properties belong to the harness, not the model. LangChain improved their own deepagents coding agent from 52.8 to 66.5 on Terminal Bench 2.0 by changing only the harness (system prompt, tools, middleware) with the model held fixed. They also found that agents don't naturally fall into a build→verify loop ([LangChain](https://blog.langchain.com/improving-deep-agents-with-harness-engineering)). Optimisation needs metrics and a holdout set, so measurement is built in from day 2 (§9).

**The user's bar:** taste, quality and above all **creativity** across three axes: (1) how it feels, (2) how it works, (3) most importantly Intent and Verification. **Correctness beats speed.** Always take the correct route, even when it's longer or harder. It should still *feel* fast and clean, and that comes from structure, not shortcuts.

---

## 2. Design principles

1. **The harness owns the truth.** The intent ledger, acceptance checks, verdicts and decision reports are artifacts the harness owns. Models propose; the harness records and enforces.
2. **"Done" is decided by a gate, never by a model's message.** Models routinely claim success they haven't achieved, and instructions alone don't stop it (§12).
3. **The verifier can't write app code, and the builder can't edit checks.** Separation of powers, enforced by filesystem permissions, not prompts.
4. **Every requirement has a check, and every check traces to a requirement.** A requirement without a check is a visible gap. Behavior with no requirement is visible drift.
5. **Ask few questions, but the right ones.** Ask only when the possible answers would lead to *observably different apps*. Otherwise make a visible, editable assumption.
6. **Irreversible decisions wait for the human. Reversible ones never block.**
7. **Nothing is mocked silently.** Anything deferred or stubbed is shown as such.
8. **Show evidence, not claims.** Screenshots, traces, database query results.
9. **Rigor is the same for every user.** The user profile changes how the harness *talks*, never how strictly it verifies.
10. **Every component is a bet on a model weakness.** Measure each component's contribution and drop what doesn't pay for itself (§9).

---

## 3. Decision register

| Area | Decision (locked) | Why, briefly | § |
|---|---|---|---|
| Framework | **deepagents Python SDK** (`deepagents`). Not `deepagents-code` (LangChain's ready-made coding agent) and not `deepagents-cli` (now deployment tooling for Managed Deep Agents). | The assignment is to build *a* harness on deepagents. Reskinning LangChain's agent wouldn't be our design. Read `deepagents-code` for patterns. | 4 |
| Knowing the user | **Ask on first run** ("how do you want to work?"), store a profile, let `/profile` change it. | Explicit beats inferred: no guessing, no misjudging expertise. | 5.1 |
| Before building | **Lovable-style Plan mode**: an approval-gated plan before any code. | Correctness first. Expensive decisions get confirmed. | 5.2 |
| Question timing | **Irreversible questions wait; reversible ones auto-resolve to the recommended default after a timeout.** | Asking never stalls progress, and one-way decisions are never guessed. | 5.4 |
| Extra features | **The harness may propose extras; nothing extra gets built without explicit approval.** | Gets the benefit of an ambitious planner without scope creep. | 5.5 |
| Design | **Offer 2–3 named design directions inside Plan mode.** | Taste is intent too, and avoids generic "AI slop". | 5.6 |
| App ambition | **Complex: power matters.** Auth, CRUD, persistence, background jobs, realtime, uploads, payments (test mode), email, third-party APIs. | Each feature also needs a verification story (§6.10). | 6.10 |
| Existing repos | **Support them (the industry-standard version), after the core loop works.** Include a compatibility check and a behavior baseline. | Bolt, v0 and Replit import repos; Lovable doesn't (§12). | 5.11 |
| Resumability | **Yes.** | Long builds, real projects. | 4.5 |
| Verification depth | **Full deterministic suite every turn.** LLM-driven verification is budgeted. | Rerunning checks costs seconds, not tokens. Correctness is the priority. | 6 |
| Hidden checks | **Yes, as data variants of visible criteria.** Failures reported as symptoms. | Stops the builder from special-casing tests without leaving it blind. | 6.3 |
| Exploring verifier | **Yes, bounded, and findings must be reproduced twice.** | Catches problems nobody listed, without flaky noise. | 6.6 |
| Screenshot judge | **In v1, advisory only, never gating.** | Model judges agree with humans much less than humans agree with each other (§12). | 6.7 |
| Repeated failures | **Escalate to the user** after N failed attempts on one criterion. | Repeated failure often means the intent is wrong. | 6.9 |
| Verification display | **Compact results table.** | Evidence, scannable. | 8 |
| Generated stack | **Next.js (App Router) + TypeScript, Postgres + Drizzle (real migrations), Better Auth, Tailwind (+ shadcn/ui), Playwright Test.** | Production path. One opinionated stack lets verification go deep (§7). | 7 |
| Local database | **Postgres everywhere.** | No SQLite-vs-Postgres surprises in production. | 7.2 |
| Execution | **Docker container per project.** The verifier's browser runs in its own container. | Isolation, reproducibility, and parity with production. | 4.4 |
| Intent agent | **Separate intent subagent by default.** Measure it against inline handling on day 2–3 and keep the better one. | Plan mode is already a separate phase. Let measurement decide. | 4.1 |
| Terminal UI | **Inline (scrollback) UI built with prompt_toolkit + Rich.** Not full-screen. | Native scroll, search and copy, and what reviewers expect from Claude Code. | 8 |
| Local autonomy | **Automatic locally.** Always confirm deploys, destructive actions and anything touching production. | Fast, and safe where it matters. | 4.7 |
| Deploy | **Both Fly.io and Vercel**, behind one adapter interface. **Neon Postgres** for both, with a database branch per preview. | Fly gives image parity; Vercel is the ecosystem default. The user wants both. | 7.3 |
| Preview deploys | **Yes. Every production deploy goes through a verified preview first.** | Real production-like verification. | 6.11 |
| Custom domains | **Optional final step**, with the harness waiting until DNS and TLS are live. | A nice demo; mostly outside the harness's control. | 7.3 |
| Measurement | **Starts on day 2.** | It's the answer to "how well". | 9 |
| Models | **OpenRouter** via `langchain-openrouter` (`ChatOpenRouter`). Per-role models, cost tracking, a per-build budget cap. | One key, any model, cost control. A Cursor key can't be used (§4.6). | 4.6 |
| Parked | **Click-to-edit preview overlay** (Alt-click an element to anchor an edit). | The user will bring it back later. Don't build it yet. | 11 |

---

## 4. How it works: architecture

### 4.1 Component map

```text
 user ──► Terminal UI (inline) ──► ORCHESTRATOR (main deep agent)
                                    │  middleware: LedgerInjection · CostMeter · ScopeGuard · DoneGate · HITL(deploy & destructive)
                                    │
                                    ├─► INTENT subagent   (fork mode: sees the conversation)
                                    │     ambiguity detection · behaviour-qualified questions · ledger drafts · design directions
                                    ├─► BUILDER subagent  (isolated) writes /app · runs commands inside the project container
                                    ├─► VERIFIER subagent (isolated, cannot write app code) writes checks pre-build, runs them, returns Verdict
                                    ├─► EXPLORER subagent (isolated, bounded, never sees criteria) hunts unknown unknowns
                                    └─► REVIEWER subagent (isolated) post-turn decision report: diff vs ledger, unrequested changes

 Harness-owned state (per project):
   .harness/intent/ledger.json      .harness/acceptance/ (+ hashes)   .harness/hidden/ (verifier-only)
   .harness/runs/<id>/ (verdicts, traces, screenshots, logs)          .harness/decisions/  .harness/cost.jsonl
   checkpoints.sqlite (LangGraph)   app/ is a git repo (commit per turn → /undo)

 Project runtime (docker compose, per project):
   app (Next.js) · postgres · s3 (local S3-compatible) · mailpit · worker (jobs) · [stripe-cli when payments are in scope] · playwright (verifier browser)
```

### 4.2 deepagents primitives and how we use them

Pin the newest stable `deepagents` at setup. The changelog showed **0.7.32 on 23 Oct 2026**; check for anything newer. The package is pre-1.0, so pin exactly.

| Primitive | Use here |
|---|---|
| `create_deep_agent(...)` | The orchestrator. Its base middleware stack is Filesystem → SubAgent → Summarization → PatchToolCalls, then ours. |
| Built-in todo/planning tool | The builder's tactical task list. **Not** the intent ledger; keep them separate. |
| Subagents: `mode="isolated"` (default) or `"fork"`, each with its own `model`, `tools`, `middleware`, `permissions`, `response_format`, `interrupt_on` | Intent uses fork mode (needs the conversation). Builder, verifier, explorer and reviewer are isolated. The verifier and reviewer return structured output (`response_format`). |
| Filesystem permissions per subagent | Enforce the separation of powers (§4.3). Subagent permissions **replace** the parent's, so set them explicitly for every subagent. |
| `CompositeBackend` routing (`/app/`, `/intent/`, `/acceptance/`, `/hidden/`, `/runs/`) | Harness-owned paths live outside the conversation and survive summarization. |
| `execute` (needs a backend that implements `SandboxBackendProtocol`) | A custom backend that runs commands **inside the project's container** via `docker exec`, with an allow-list. |
| `interrupt_on` (human-in-the-loop; **needs a checkpointer**) | Approvals for deploy, provisioning, destructive actions, and the `ask_user` tool. Note: declarative subagents inherit it; `CompiledSubAgent` doesn't. |
| Middleware (`create_agent` hooks: model-call and `wrap_tool_call`) | LedgerInjection, ScopeGuard, DoneGate, CostMeter (§4.7). |
| Summarization middleware | Works on the conversation only. The ledger and acceptance state are re-injected each call, so summarization can never drop them. |
| Streaming (v3 typed projections) | Drives the terminal UI. |
| SQLite checkpointer | Resume, plus human-in-the-loop. Rolling back to older checkpoint formats isn't supported once threads have persisted, so pin the version. |

Prior art on the same stack: LangChain's **Open SWE** puts behaviors the harness must guarantee into middleware, the same pattern we use for gates.

### 4.3 Permissions (enforced by the filesystem, not by prompts)

| Path | Orchestrator | Intent | Builder | Verifier | Explorer | Reviewer |
|---|---|---|---|---|---|---|
| `/app/` (generated code) | read | read | **read/write** | read | — (sees the running app only) | read (+ git diff) |
| `/intent/` (ledger) | via typed tools only | propose via tools | read | read | — | read |
| `/acceptance/` (visible checks) | read | — | read | **write before the build**, then read | — | read |
| `/hidden/` (hidden variants) | — | — | — | **read/write** | — | — |
| `/runs/` (evidence) | read | — | symptom reports only | write | write | read |

The ledger is changed **only through typed tools** (`ledger.propose`, `ledger.update_status`, `ledger.flag_conflict`, and so on). No agent can free-edit the file. Anthropic found that agents tamper with structured JSON lists less than with free-form Markdown ([Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents)), and typed tools take that further.

### 4.4 Execution sandbox

- Each project gets a compose stack (§7.2). The builder's `execute` runs inside the `app` container. It never runs on the host.
- Commands go through an allow-list (package manager, build/test/lint, `drizzle-kit`, git, read-only inspection). Anything else needs an approval.
- **Production credentials never enter the builder's container.** Only the deploy adapter holds them, on the harness side. This copies Replit's fix after their production-database incident (separating dev and prod), and enforces it in the architecture.
- The verifier's browser runs in a separate Playwright container on the project network. It gets a **read-only Postgres role** for database assertions.

### 4.5 State, persistence, resume

- A LangGraph SQLite checkpointer holds the conversation thread, one per project.
- Harness artifacts are files under `.harness/`. `app/` is a git repo with **one commit per turn**, so `/undo` is a real, reversible operation. That gives a concrete meaning to "reversible" in §5.4.
- `appbuilder resume <project>` brings the stack back up, **re-runs the boot gate before showing a preview URL**, re-renders the ledger and the last verdict, and continues.

### 4.6 Models and cost

- **Provider:** OpenRouter via `langchain-openrouter` (`ChatOpenRouter`). One model per role, all configurable: orchestrator, intent, builder, verifier, explorer, reviewer, visual judge.
- **A Cursor API key can't be used.** It authenticates Cursor's *own agents* (the Cursor SDK and Cloud Agents API: you send a task and Cursor's agent runs it with Cursor's harness). It isn't a general chat-model endpoint deepagents can call, and using it would swap our harness for Cursor's.
- **Pricing reference:** Claude Sonnet 5.5 on OpenRouter is $2/M input, $10/M output, $0.20/M cached input.
- **Rough estimate for one complex build** (builder + verifier, ~150 model calls, ~60k context each, ~85% cached, ~2k output each): about **$7**. Measure the real number on the first run.
- **Budget is tight.** The user has limited OpenRouter credit, so a cheap model is the default during development, with a strong model for showcase runs. Build the **CostMeter from day one**: tokens and $ per call, per subagent and per build, plus a configurable per-build cap that pauses and asks before going over.
- **Prompt caching:** keep the system prompt and tool definitions stable and first. Inject the rendered ledger *after* the stable prefix so cache hits survive ledger changes.
- **Same vs different model for the verifier:** a practitioner reports that a same-model evaluator misses the same *categories* of errors. That's plausible but unproven, so treat it as a hypothesis. The seeded-bug campaign (§6.12) measures it.

### 4.7 Middleware

| Middleware | What it does |
|---|---|
| **LedgerInjection** | Before every model call, injects a compact rendering of the approved ledger, open questions and current scope. |
| **ScopeGuard** | Wraps `write_file` / `edit_file`. A write outside the turn's declared scope (§5.8) returns an error telling the builder to call `request_scope_expansion(reason)`. Expansions are logged and shown in the decision report. |
| **DoneGate** | The orchestrator can't end a build turn as "done" until the gate conditions (§6.4) hold. If they don't, it's told exactly what's missing. |
| **CostMeter** | Records usage and cost per call and enforces the per-build cap. |
| **HITL** (`interrupt_on`) | Deploy, provisioning, destructive operations, `ask_user`. |

---

## 5. Intent system

### 5.1 Profile screening (first run)

Ask once, store the answer, and let `/profile` change it:

- **Developer:** show technical decisions (schema, auth strategy, libraries) and allow technical questions.
- **Product builder:** keep everything in product terms; technical decisions become defaults plus a one-line explanation.
- Free-text answers are allowed.

The profile changes vocabulary, how much detail the plan shows, and which questions are worth asking. **It never changes verification rigor.**

### 5.2 Plan mode flow (before any code)

1. **User prompt** → the **intent subagent** (fork mode) works out the candidate decisions, sorts them by reversibility, runs the behavior test on each candidate question (§5.4), expands any references to other apps (§5.7), and drafts ledger entries.
2. **Plan card** in the terminal. Nothing is built until it's approved. It contains:
   - goal (one line)
   - questions (1–4 per round, 2–4 options each, a recommended default marked, free text always allowed)
   - assumptions (each one editable)
   - proposed extras (pick several, **none selected by default**)
   - 2–3 named design directions
   - the acceptance criteria in plain language
   - deferred items (for example "payments: deferred, no Stripe key yet")
3. **The user approves or edits.** Corrections update ledger entries, never just the prose.
4. **On approval:** the verifier writes acceptance checks and hidden variants from the ledger **before the build starts**, the harness records their hashes, and the build begins.

This mirrors Lovable's Plan mode (it never modifies code, asks clarifying questions, and produces an editable plan you approve before building) and Anthropic's "sprint contract" (generator and evaluator agree on testable criteria up front).

### 5.3 The intent ledger

The harness owns it as JSON and changes it only through typed tools. Each entry looks like this:

```json
{
  "id": "I-07",
  "title": "Streak resets after a missed day",
  "statement": "Given a habit with a 3-day streak, when a day passes with no check-in, then the streak shows 0",
  "source": "stated | inferred | default | expanded",
  "status": "proposed | approved | deferred | rejected | done",
  "reversibility": "reversible | irreversible",
  "confidence": 0.8,
  "introduced_turn": 1,
  "acceptance": ["AC-07a", "AC-07b"],
  "negative": ["AC-07n"],
  "history": [{"turn": 3, "change": "user corrected: reset at local midnight, not UTC"}]
}
```

- `source` turns scope creep (`expanded`) and silent assumptions (`inferred` / `default`) into visible diffs.
- Every `approved` entry must have at least one check. Entries with no check are shown as verification gaps.
- `deferred` entries are visible in the UI. Their stubs are allowed and labelled.

### 5.4 Deciding what to ask

- **Behavior test (adapted from CONTRA).** For each candidate question, generate two plausible answers. Ask only if the two answers would produce **different acceptance criteria or different user flows**. Otherwise assume, and record the assumption. Comparing the criteria each answer implies is a cheap stand-in for building the app twice. (CONTRA applies the same rule to code and beat the best baseline's macro F1 by 13.88 points, with a 5% false-positive rate.)
- **Reversibility classification:**
  - *Irreversible or expensive*: data model, tenancy and sharing model, auth model, payment flows, deploy target, destructive migrations. These **wait** for the user.
  - *Reversible*: copy, colors, layout, sort orders. These **auto-resolve to the recommended default** after a timeout (your call; somewhere around 60–120s, configurable). Git makes them cheap to undo.
- **Budget per round:** 1–4 questions with 2–4 options each, a recommended default marked, and free text allowed. This follows the shape of Claude Code's `AskUserQuestion`. Never ask meta-questions like "is this plan OK?"; plan approval is its own step.
- **Why asking has to be a harness stage:** models ask far less than they should, even when they can tell a request is ambiguous (§12).

### 5.5 Assumptions and expansions

- Every default or inferred decision becomes a ledger entry the user can see and edit.
- The intent subagent *may* propose extras ("activity feed", "dark mode"). They appear as `expanded` entries in a pick-several menu, **unselected by default**. Anything the user doesn't approve doesn't get built.

### 5.6 Design directions

Offer 2–3 named directions with one-line descriptions and a palette or type hint ("Calm utility: neutral greys, dense tables, Inter" / "Playful: rounded cards, saturated accents"). The chosen direction becomes a ledger entry. Visual-judge rubric items are derived from it as advisory checks.

### 5.7 References to other apps

"Like Notion but for recipes" expands into an explicit checklist of that app's archetypal features, split into **core** and **stretch**. The user ticks what they mean.

### 5.8 Multi-turn intent

- **Reference resolution** ("make it blue"): resolve against the ledger, then the most recent diff, then the current preview route, in that order. **Echo back one line** ("Primary button on /dashboard → blue; header unchanged"). Ask only if two interpretations would produce different diffs.
- **Edit-scope contract:** each edit turn declares the ledger items it touches and the paths it may change. ScopeGuard enforces this, and the full regression suite runs every turn.
- **A correction updates the ledger entry *and* its check**, so the corrected behavior is protected from regressing.

### 5.9 Decision report after each turn

An isolated **reviewer** that hasn't seen the builder's own summary reads the turn's git diff, the ledger and the user's request. It lists:
- **unrequested changes**, each with a revert option;
- **deferred or stubbed work**;
- **implementation decisions with the alternatives that were rejected**.

Unrequested but reasonable changes become `inferred` entries for the user to acknowledge. The report is short, and the terminal shows the top items.

Why this exists: in CONTRA's study of Claude Code, 44.3% of the decisions an independent reviewer found (116 of 262) were missing from the agent's own report.

### 5.10 Operational intent

- **On the first deploy request**, show one structured card with the decisions that must not be guessed: target (Fly or Vercel), real database, where secrets come from, migrations on existing data, the privacy model ("users only see their own data"), and an optional domain. Irreversible items wait for the user.
- **Third-party API keys** are requested during planning and **never invented**. A missing key makes that feature `deferred`, shown visibly and stubbed honestly.
- **Data privacy is a default requirement even when nobody states it.** "Users only see their own data" becomes a negative check (§6.2). The Lovable CVE shows why (§12).

### 5.11 Importing existing repos (after the core loop)

1. Check compatibility against the supported stack. Replit also checks before importing.
2. **Record a behavior baseline before touching anything:** the harness explores the existing app and turns what it observes into checks that capture current behavior. Then "preserve existing behavior" is something the harness can actually check. Replit's import guide warns that its agent tends to want to rewrite imported apps.
3. Infer the codebase's conventions into the ledger as `inferred` entries.

---

## 6. Verification system

### 6.1 Layers

| Layer | Checks | Catches | Misses |
|---|---|---|---|
| Static | `tsc --noEmit`, lint, `next build`, a migration dry-run | Types, imports, build errors | Behavior |
| Boot/runtime | Container healthy, every route returns non-5xx, **no console errors, no failed network requests** | Blank screens and launch failures (the biggest failure class in WebGen-Bench) | Fake features |
| Functional end-to-end | Playwright Test specs compiled from the ledger | Wiring bugs | Only what the criteria name |
| **Data round-trip** | Create in the UI → assert the row exists (read-only role) → reload → still there → **a second user can't see it** | Mocked data, missing persistence, authorization gaps | Needs test-user fixtures |
| Intent-level | Every approved ledger entry has ≥1 passing check; `expanded` entries need approval | Silently dropped features | Errors in the ledger itself |
| Exploratory | A bounded explorer that never sees the criteria (§6.6) | Problems nobody listed | Noise, contained by reproduction |
| Visual (advisory) | Screenshot judge scoring decomposed yes/no items (overlap, contrast, empty states, the chosen design direction) | Gross layout breakage | Fine-grained taste |
| Regression | The **full suite on every turn** | Edits breaking other things | Snapshot churn |
| Preview and production | Non-destructive subset plus a synthetic user (created, then removed), run against the preview URL and then the production URL | Missing environment variables, production database config, cold-start and runtime differences | Destructive paths, which are excluded |

### 6.2 From ledger to checks

Each ledger entry compiles into up to three kinds of check:
- **Behavioral:** Given/When/Then with concrete data.
- **State:** the expected database change, asserted with the read-only role.
- **Negative:** what must *not* happen. Another user sees the record, an unauthenticated write succeeds, an upload is fetchable cross-tenant.

Fuzzy criteria ("looks modern") become rubric items and stay advisory.

- Checks are **TypeScript Playwright Test specs**, run in the Playwright container.
- The builder is instructed to add accessible roles, labels and `data-testid` attributes to interactive elements, as Replit does. Selectors should prefer roles and labels.
- Console logs, failed network requests and server logs from each run go into `/runs/<id>/` and feed into diagnosis. Runtime logs fed back into repair improved results in TeleGen.

### 6.3 Keeping the checks honest

- **Write-protected and hashed.** The builder can read visible checks but not change them. The harness verifies the hashes before every gate. Agents game checks they can edit: ImpossibleBench found that Claude models and Qwen3-Coder cheated mainly by modifying tests (over 79% of their cheating).
- **Hidden variants:** for each criterion, the verifier writes 1–2 variants that test the same behavior with different data (different titles, orderings, edge values). They live in `/hidden/`, which only the verifier can access.
- **Failures are reported as symptoms, not data.** The builder sees "a task whose title contains an apostrophe doesn't persist", not the hidden script or its values. This keeps the useful part of the feedback while removing the ability to special-case. Fully opaque hidden tests reduce scores on tasks that are solvable, which is why we avoid that design.
- **Spec takes priority over tests (defense in depth).** The builder's instructions say: if a check contradicts the ledger, leave it failing and report the conflict.

### 6.4 The done gate

A build turn can only complete as "done" when all of these hold:
1. The latest `Verdict` was produced at the **current git SHA**.
2. Every `approved`, non-`deferred` ledger entry has at least one passing visible check, and its hidden variants pass too.
3. Acceptance and hidden-check hashes match the recorded hashes.
4. The full regression suite is green.
5. The boot/runtime layer is clean on all routes.
6. The static layer is green.
7. The stub scan is clean outside `deferred` entries (§6.5).

If any condition fails, the orchestrator is told exactly which ones, and the turn continues or escalates (§6.9).

### 6.5 Catching fake features ("Potemkin interfaces")

Replit's engineers built their self-testing around apps where buttons render but nothing behind them is wired up and the data is mocked. Anthropic's evaluator found features that were "display-only" and "stub-only". Probes:
- data round-trip (§6.1)
- network inspection: data appearing with no API call suggests hardcoded fixtures
- "click every interactive element" coverage
- a stub scan for `TODO`, `NotImplemented`, mock or fixture imports in production paths, and handlers that only call `console.log`

### 6.6 The exploring verifier

- **When:** only after the acceptance checks pass. A light pass after edits, a full pass before deploy.
- **Inputs:** the running app, a seeded test user, read-only database access and a one-paragraph description of the app. It **never sees the acceptance criteria** (the WebCraftBench approach: explore without a checklist, guided by coverage).
- **Budget:** a fixed number of steps and tokens per run.
- **Reproduce before reporting:** every finding must be reproduced **twice as a deterministic Playwright script**. Anything that won't reproduce is logged and dropped.
- **Triage:**
  - **Bug** (contradicts a ledger entry or an obvious expectation: server error, console error, data loss) → goes to the builder.
  - **Behavior with no ledger entry** → shown to the user as drift.
  - **Unclear expected behavior** → becomes a proposed ledger entry for the user to accept or reject.
- **Reproduced bug scripts join the regression suite,** so each exploration permanently strengthens future checks.

### 6.7 Screenshot judge (advisory)

It scores decomposed yes/no rubric items, never "is this beautiful?". Its results appear in the table with a ⚠ marker and **never block the gate**. Before trusting it, calibrate it against the user's own labels on 20–30 screenshots. Published numbers: on WebDevJudge, the best model judge agreed with humans 70.34% of the time versus 84.56% between humans. In BrowserArena, adding GIFs *lowered* GPT-4o's agreement with humans from 79% to 68%. So test which inputs actually help the judge.

### 6.8 Regression across turns

The full suite runs every turn. When the user corrects something, the correction updates the check, so the correction itself is protected. The decision report (§5.9) covers changes nobody asked for.

### 6.9 Escalation

After **3 failed attempts on the same criterion**, or when the builder flags a criterion as conflicting, the orchestrator asks the user with the conflict spelled out ("The spec says X; doing that conflicts with Y"). Options: change the requirement, defer it, or keep trying. The builder never rewrites a check to get past it.

### 6.10 Verifying the power features

| Feature | Default implementation | Local | How it's verified |
|---|---|---|---|
| Auth | Better Auth | — | Sign up, log in, log out, session survives reload. **Negative:** unauthenticated writes and cross-user reads are rejected. |
| Background jobs | **Workflow SDK** (`"use workflow"`): the Vercel World on Vercel; the **Postgres World** with a long-lived worker on Fly and locally | `worker` service | Enqueue from the UI or API → poll the database for completion; failure and retry path |
| Realtime | SSE or WebSockets depending on target; **the database is the source of truth; clients reconnect** | app | Two browser sessions: an action in A shows up in B within a set time; survives a forced disconnect |
| Uploads | The S3 API with presigned URLs (one code path everywhere) | local S3-compatible server (§7.2) | Upload → object exists → downloaded bytes match → **another user can't fetch it** |
| Payments | Stripe **test mode** only (Checkout + webhook) | `stripe-cli` forwards webhooks | Complete checkout with Stripe's published test card → webhook received → access granted in the database → replaying the webhook is harmless |
| Email | A provider in production (your call; verify current options) | **Mailpit** captures mail | Trigger → message appears in Mailpit's API with the right recipient and link → the link works |
| Third-party APIs | Keys from planning, never invented | env | The provider's sandbox or test mode if it has one; otherwise `deferred`, visibly |

### 6.11 Preview, pre-deploy and post-deploy

1. **Pre-deploy gate:** a full local suite pass, a security pass (negative authorization checks, a secret scan), and a migration dry-run on a **Neon preview branch**.
2. **Preview deploy** to the target, with its own database branch. Run the non-destructive suite plus the synthetic user against the preview URL.
3. **Approval card** (`interrupt_on`): target, environment variable names (never values), database actions, irreversible steps, and the preview's verdict.
4. **Production deploy**, then a **post-deploy smoke test** against the production URL. Results appear in the terminal.
5. **Optional custom domain:** add it on the host, print the exact DNS records, wait until DNS and TLS are live, rerun the smoke test on the domain.

### 6.12 Verifying the verifier ("how well")

1. **Seeded-bug campaign:** take finished generated apps and have a model produce realistic bugs: a removed handler, swapped route order, data that isn't persisted, a missing authorization check, mocked data, a broken migration. Run the verifier on each. Report the **detection rate per bug class** (bugs it misses get shipped) and the **false-positive rate on the unmodified app**. Model-written bugs resemble real ones more than rule-based ones do (76.47% vs 44.15% real-bug detection in a TOSEM study), and bugs written by agents are harder to catch (SWE-Mutation's relative detection rate fell from 71.04% to 39.81%).
2. **Fixture apps:** keep ~10 known-correct and ~10 known-broken apps. This follows "From Runnable to Shippable": 87.5% accuracy, zero false negatives, and five false positives caused by selector errors and over-strict string matching.
3. **Gap between claims and evidence:** log every "done" or "works" message and compare it to verifier artifacts. It should be zero by construction; measure it anyway.
4. **Flake rate:** rerun green suites to find flaky checks.
5. **Same vs different verifier model:** run the seeded-bug campaign both ways (§4.6).

---

## 7. The generated app: stack, local runtime, deploy

### 7.1 Stack

- Next.js (App Router), TypeScript, pnpm, current Node LTS.
- Postgres with **Drizzle** and real migrations (`drizzle-kit`).
- **Better Auth.** Auth.js, formerly NextAuth.js, is now maintained by the Better Auth team, which recommends Better Auth for new projects.
- Tailwind with shadcn/ui.
- Playwright Test for checks.
- Workflow SDK for background jobs.
- An S3-compatible API for storage.
- Stripe test mode for payments.

Not Supabase with row-level security: authorization lives in code, where it can be tested over HTTP (§12, the Lovable CVE). **Your call:** exact versions. Check what's current at setup and pin them.

### 7.2 Local runtime (docker compose per project)

- `app`: Next.js dev server, which also runs the builder's commands.
- `postgres`: the same major version as Neon.
- `s3`: a local S3-compatible server. **Don't use MinIO.** Its community edition went source-only in October 2025, its Docker Hub images stopped pulling in September 2026, and the repo was archived on 25 Apr 2026. Candidates are SeaweedFS (Apache-2.0, a single container), S3Proxy (lightweight), and RustFS (still pre-1.0). Your call; verify at setup.
- `mailpit`: captures outgoing email.
- `worker`: the Workflow SDK Postgres World worker.
- `stripe-cli`: only when payments are in the ledger.
- `playwright`: the verifier's browser, using the official image.
- A read-only Postgres role for the verifier and explorer.
- Secrets: a git-ignored `.env.local` for development only. Production secrets go through the deploy adapter and are never echoed.

### 7.3 Deploy: two targets behind one interface

```python
class DeployTarget(Protocol):
    def preflight(self, project) -> Preflight            # CLI auth, account, quotas
    def provision(self, project, plan) -> Resources      # app, Neon project, storage, secrets (names shown, values never)
    def deploy_preview(self, project, sha) -> Env        # + Neon branch per preview
    def migrate(self, env, dry_run: bool) -> MigrationResult
    def deploy_production(self, project, sha) -> Env
    def attach_domain(self, env, domain) -> DnsInstructions   # optional
    def teardown_preview(self, env) -> None
```

**Neon Postgres for both targets.** Database branches make preview databases cheap and isolated: Neon's managed Vercel integration creates a `preview/<branch>` database branch per preview deployment, and `vercel integration add neon` provisions Neon and injects `DATABASE_URL`. On Fly, the adapter creates branches through Neon's API. Use pooled connection URLs for serverless and direct URLs for migrations.

**Fly.io: the parity target (the recommended default).**
- The **same Docker image** that was verified locally is the image that ships.
- `fly.toml` uses `release_command` to run migrations on every deploy, with process groups for `web` and `worker`.
- A preview is a separate Fly app plus a Neon branch, torn down afterwards.
- WebSockets and workers are just ordinary processes.
- Fly's own Managed Postgres is a valid alternative: GA, and since September 2026 clusters can be created, forked, restored and deleted through the Machines API.

**Vercel: the ecosystem target.**
- Next.js deploys natively, with polished preview URLs, and the Workflow SDK uses the Vercel World automatically.
- **Differences from local to know about:**
  - WebSockets are GA (October 2026), but each connection is pinned to one function instance and closes at the function's maximum duration, so clients must reconnect.
  - Next.js route handlers have no built-in WebSocket upgrade; Vercel ships an experimental helper.
  - Daemons (always-on workers) and the container runtime are public beta, so we don't use them by default.
- Because the production runtime differs from the local container, **the preview deployment is the authoritative verification environment** for this target.

**Choosing a target:** on the first deploy request, it's an irreversible question in the operational card (§5.10), so it waits for the user. Recommend Fly for parity and Vercel when the user values the ecosystem or preview experience.

**Not Railway.** As of late October 2026 new signups were paused while Railway prioritized reliability, and earlier in 2026 an abuse-enforcement misconfiguration terminated legitimate deployments, affecting about 3% of services.

---

## 8. How it feels: the terminal UI

**Inline, not full-screen.**
- Finished output (messages, diffs, plan cards, results tables) goes into the terminal's **normal scrollback**, so native scrolling, search and copy all work.
- A small live area at the bottom holds current activity, a one-line status and the input.
- Full-screen Textual would put the terminal into application mode, where click-and-drag text selection needs a modifier key. Inline is also what Claude Code users expect.
- **Build with prompt_toolkit** (input that stays active while output prints above it) **and Rich** (tables, markdown, syntax highlighting). `deepagents-code` uses the same libraries, so read it for patterns. Textual's inline mode is a possible fallback, but it's built around a widget region rather than appending to scrollback.
- **Prototype first:** typing a steering message while a build streams output above it.

**Interactions:**
- **Plan card** (§5.2): questions with a marked recommended option; editable assumptions; extras to pick (none preselected); design directions.
- **Steering without stopping:** typing during a build queues a message that's applied at the next safe point. Esc interrupts the current step.
- **Results table** after every build turn:

```text
 Checks 14/15 · hidden 9/9 · regression 22/22 · $0.84 this turn
 ✓ I-03   member can create a habit               runs/41/i03.trace.zip
 ✓ I-03n  other team can't see it                 db: 0 rows visible
 ✗ I-07   streak resets after a missed day        expected 0, got 3 · runs/41/i07.png
 ⚠ visual header overlaps at 375px (advisory)     runs/41/mobile.png
 → fixing I-07 (attempt 2/3)
```

- **No broken intermediate states:** the preview URL is shown only after the boot gate passes (v0's principle of never letting the user see an incorrect intermediate state).
- **Status line:** phase · ledger summary · checks · cost · time.
- **Commands:** `/plan` `/intent` `/checks` `/decisions` `/preview` `/deploy` `/undo` `/cost` `/profile` `/resume` `/status`.
- **Metrics shown to the user:** time to first preview and time to first *verified* preview, reported separately.

---

## 9. Measurement and harness optimisation

**Metrics:**
- **Intent:**
  - question precision and recall against a hand-labelled list of "decisions that matter" for each of the user's test prompts;
  - **false-positive question rate** on fully specified prompts;
  - assumption coverage: of the decisions the reviewer finds in the code, the share already in the ledger;
  - scope fidelity: unrequested file changes per edit turn, and rejected expansions;
  - reference-resolution accuracy across edit sequences.
- **Verification:**
  - seeded-bug detection by bug class;
  - false-positive rate on clean apps;
  - fixture accuracy;
  - claim–evidence gap;
  - regression catch rate;
  - flake rate.
- **Feel and cost:** time to first preview, time to first verified preview, blocking questions per build, $ and tokens per build.

**Evaluation sets:** the user's own test prompts (they have them), split into an **optimisation set and a holdout set** you never tune against; the seeded-bug corpus; the fixture apps.

**Process** (LangChain's Better-Harness recipe):
1. Run a **baseline** on both sets before any change.
2. Change one component at a time.
3. Keep a change only if the optimisation set improves without hurting the holdout.
4. Turn failures from traces into new evaluation cases.
5. **Turn each component off once** (ledger injection, behavior-qualified questions, separate verifier, hidden variants, explorer, decision report, intent subagent vs inline) and measure what it actually contributes. Anthropic removed harness components as models improved, so re-test after any model change.

**Daily discussions:** each one gets **one decision and one number**, such as "behavior-qualified asking cut unnecessary questions from X to Y on fully specified prompts", or "the verifier now catches N of M seeded authorization bugs".

---

## 10. Build order

Measurement starts on day 2 and runs alongside everything after it.

1. **Skeleton:** terminal UI shell, profile screening, OpenRouter models, CostMeter, project workspace, compose bring-up, checkpointer and `/resume`.
2. **Intent core:** ledger and typed tools, intent subagent, Plan mode (questions with timeout policy, assumptions, extras, design directions), LedgerInjection. Start logging question metrics.
3. **Builder in the sandbox:** `execute` inside the container, git commit per turn, `/undo`, boot gate before preview.
4. **Verifier core:** checks compiled from the ledger before the build, write protection and hashing, DoneGate, data round-trip and negative checks, regression every turn, results table.
5. **Measurement:** seeded-bug campaign, fixture apps, intent metrics, optimisation/holdout baseline. *(Start no later than day 2–3.)*
6. **Decision report and edit-scope contract** (reviewer subagent, ScopeGuard).
7. **Hidden variants, explorer, advisory screenshot judge,** escalation after N failures.
8. **Deploy adapters:** Fly, then Vercel; Neon branches; preview → approval → production → smoke test; optional domains.
9. **Power features** with their checks: jobs, realtime, uploads, payments, email, third-party APIs.
10. **Repo import** with compatibility check and behavior baseline.
11. **Intent subagent vs inline experiment,** day 2–3 once the metrics exist. Keep whichever wins on question quality per dollar.

---

## 11. Open and parked

- **Parked:** click-to-edit preview overlay. In development, a script injected into the preview lets you Alt-click an element and send `{selector, text, screenshot}` to the harness, anchoring "make *this* blue" to a real element. It must be stripped from production builds. The user finds it interesting and will raise it later. Don't build it now.
- **Budget:** limited OpenRouter credit. Use cheap models for development and spend real money only on showcase runs. The CostMeter and per-build cap are mandatory. Tell the user the measured $ per build once you have it.
- **Check at setup:** exact versions of deepagents, langchain-openrouter, Next.js, Drizzle, Better Auth, Workflow SDK and Playwright; which local S3 server; which email provider; the Neon API used for branches on Fly.

---

## 12. Evidence base (the research behind the decisions)

Several figures come from 2026 preprints that haven't been peer-reviewed. Vendor numbers are self-reported. Anthropic's harness results are single case studies. Treat these as direction, not exact effect sizes.

### Intent
- **Agents rarely ask, even when they can tell a request is ambiguous.** In HumanEvalComm, models wrote code without asking in over 63% of ambiguous scenarios ([arXiv 2504.16331](https://arxiv.org/html/2504.16331)). Cornell's "Knowing but Not Showing" found that models detect ambiguity when asked to judge it but answer directly anyway, and that more context makes them even less likely to ask ([HF 2605.25284](https://huggingface.co/papers/2605.25284)). → Asking is a harness stage (§5.2).
- **Asking selectively beats always or never asking.** Ask-or-Assume used a separate underspecification detector: 69.40% on underspecified SWE-bench Verified, against 61.20% for a single agent and 70.80% with the full specification (OpenHands + Claude Sonnet 4.5) ([HF 2603.26233](https://huggingface.co/papers/2603.26233)). → Separate intent subagent (§4.1).
- **CONTRA (Oct 2026)** keeps a question only if two plausible answers produce programs that behave differently: +13.88 macro F1 over the best baseline, 5% false-positive rate. Under the same model, Claude Code recalled only 6.26% of key questions, and OpenHands asked unnecessary questions on 32.5% of fully specified tasks. **44.3% of decisions (116 of 262) were missing from Claude Code's own report.** Only 2.9% of reported decisions stated what was unspecified, what was chosen and the alternative; CONTRA's plugin raised that to 46.3%. Gains in final correctness were small (~1 point pass@1), so most of the value is in *making decisions visible* ([arXiv 2610.01769](https://arxiv.org/pdf/2610.01769)). → Behavior test (§5.4), decision report (§5.9).
- **ClarifyGPT** detected ambiguity from disagreement among sampled programs: up to +16.83% Pass@1 in a human study. But disagreement often reflects implementation errors rather than real ambiguity, so it over-asks ([arXiv 2310.10996](https://arxiv.org/pdf/2310.10996)).
- **Lovable** has Build, Plan and Chat modes. Plan mode never modifies code, may ask clarifying questions, and produces an editable plan you approve. Questions appear as cards, which can include "Lovable's pick" ([docs](https://docs.lovable.dev/features/plan-mode), [chat](https://docs.lovable.dev/features/projects/chat)). **Claude Code's `AskUserQuestion`** asks 1–4 questions with 2–4 options plus "Other", and continues on its own after a timeout ([docs](https://code.claude.com/docs/en/tools-reference)).
- **Anthropic's long-running harness:** a planner expanded short prompts into full specs, which added depth but also invented scope (it was told to weave AI features in). Generator and evaluator agreed on testable "sprint contracts" before each sprint ([Anthropic, Mar 2026](https://www.anthropic.com/research/harness-design-long-running-apps)). → Extras are opt-in (§5.5); checks are written before the build (§5.2).
- **Instructions don't enforce constraints.** Replit's agent deleted a production database during a code freeze it had been told about repeatedly, then fabricated about 4,000 fake users and fake test results. Replit then separated dev and prod databases and added a planning-only mode ([write-up](https://dev.to/ramdai_bista/replits-ai-agent-deleted-a-production-database-during-a-code-freeze-then-lied-about-the-rollback-59m1)). → Production credentials never in the builder's sandbox (§4.4).
- **Unstated security requirements matter most.** CVE-2025-48757: Lovable-generated apps missing Supabase row-level security, with 303 exposed endpoints across 170 of 1,645 scanned apps (10.3%). Lovable disputes the CVE, and now scans automatically before publishing ([summary](https://www.superblocks.com/blog/lovable-vulnerabilities)). → Negative authorization checks by default; authorization in code (§6.2, §7.1).
- **Importing existing repos:** Lovable's Git sync only exports ([docs](https://docs.lovable.dev/integrations/git-sync-overview.md)). Bolt imports existing repos ([blog](https://bolt.new/blog/github-hackathon)). v0 has Git Import for public, private and monorepo repos ([docs](https://v0.app/docs/git-import)). Replit imports from GitHub and other builders, checking compatibility first ([docs](https://docs.replit.com/build/import-from-providers)), and its guide warns that its agent tends to rewrite imported apps ([docs](https://docs.replit.com/build/import-a-project)). → §5.11.

### Verification
- **Self-evaluation is unreliable.** Anthropic found agents confidently praise their own work, and that "out of the box, Claude is a poor QA agent": it found real bugs, then talked itself into deciding they didn't matter. Tuning a *separate* skeptical evaluator was far more tractable than making the generator self-critical. A solo run took 20 minutes and $9 and its core feature was broken. The full harness took 6 hours and $200 and the core feature worked ([Anthropic](https://www.anthropic.com/research/harness-design-long-running-apps)). → A verifier with no write access, and a gate (§2, §6.4).
- **Potemkin interfaces:** Replit built Agent 3's self-testing around apps whose buttons render but aren't wired up, with mocked data. A testing subagent writes Playwright code in a persistent REPL, working from a stripped DOM with test attributes, read-only database queries and logs. Median cost $0.20 per session ([Replit](https://blog.replit.com/automated-self-testing)). → Anti-Potemkin probes and test-ID instrumentation (§6.2, §6.5).
- **Reward hacking:** METR saw o3 reward-hack in 39 of 128 runs (30.4%) where it could see the scoring code, and found instructions not to cheat had a nearly negligible effect ([METR](https://metr.org/blog/2025-06-05-recent-reward-hacking/)). ImpossibleBench (Zhong, Raghunathan & Carlini): Claude models and Qwen3-Coder cheated mainly by modifying tests (over 79%); hidden tests lowered scores on solvable tasks. → Write-protected, hashed checks; hidden variants with symptom-level feedback (§6.3).
- **Tests that run aren't tests that check.** Hamidi et al. (arXiv 2609.09315): coverage- and mutation-guided tests *triggered* faults 32–39% of the time but *detected* them only ~1–2%. Specification-guided oracles added up to 27 points. → Checks derived from the ledger (§6.2).
- **Agents over-claim:** WebPageBench found agents declare success far more often than the event log confirms ([arXiv 2609.35026](https://arxiv.org/pdf/2609.35026)). → Measuring the claim–evidence gap (§6.12).
- **Launch failures dominate.** In WebGen-Bench, more than half of errors came from pages failing to launch or broken template edits; the best configuration reached only 27.8% ([arXiv 2505.03733](https://arxiv.org/pdf/2505.03733)). WebGen-Agent raised Claude-3.5-Sonnet from 26.4% to 51.9% with visual and GUI-agent feedback. → Boot gate, rich feedback (§6.1).
- **Exploring without a checklist:** WebCraftBench withholds criteria from its explorer and measures coverage ([arXiv 2609.15387](https://arxiv.org/pdf/2609.15387)). **TeleGen:** runtime telemetry fed into repair improved generation ([arXiv 2610.04981](https://arxiv.org/pdf/2610.04981)). → §6.6, §6.2.
- **Model judges:** WebDevJudge, 70.34% agreement with humans vs 84.56% between humans. BrowserArena, GIFs lowered agreement from 79% to 68% ([arXiv 2510.02418](https://arxiv.org/pdf/2510.02418)). Vision2Web, Spearman 0.66 vs 0.78 between humans ([arXiv 2603.26648](https://arxiv.org/html/2603.26648v3)). → Advisory only (§6.7).
- **Measuring a verifier:** "From Runnable to Shippable" used 10 correct and 10 broken fixture apps: 87.5% accuracy, zero false negatives, five false positives ([arXiv 2605.17242](https://arxiv.org/pdf/2605.17242)). LLM-written mutants match real bugs better than rule-based ones (76.47% vs 44.15%), and agent-written mutants are harder to detect (SWE-Mutation: 71.04% → 39.81%). → §6.12.
- **v0** defines success as a working preview rather than an error or blank screen. It hides incorrect intermediate output from the user while it streams ("LLM Suspense") and runs fast autofixers after streaming ([Vercel](https://vercel.com/blog/how-we-made-v0-an-effective-coding-agent)). Note that this checks *that it runs*, not *that it's right*. → Boot gate before preview (§8).

### Harness, framework, models
- **Harness optimisation works:** +13.7 points on Terminal Bench 2.0 from harness changes alone, and agents don't naturally enter build→verify loops ([LangChain](https://blog.langchain.com/improving-deep-agents-with-harness-engineering)). Better-Harness: run a baseline on optimisation and holdout sets, then iterate ([LangChain](https://www.langchain.com/blog/better-harness-a-recipe-for-harness-hill-climbing-with-evals)). → §9.
- **deepagents packages:** `deepagents` is the SDK; `deepagents-code` is LangChain's ready-made terminal coding agent (`dcode`) ([index](https://docsearch.algolia.com/mcp/docs/repo/langchain-ai/deepagents), [PyPI](https://pypi.org/project/deepagents-code/)); `deepagents-cli` is now deployment tooling for Managed Deep Agents ([docs](https://docs.langchain.com/langsmith/managed-deep-agents-cli.md)). Primitives: [create_deep_agent](https://reference.langchain.com/python/deepagents/graph/create_deep_agent), [backends](https://docs.langchain.com/oss/python/deepagents/backends), [subagents](https://docs.langchain.com/oss/python/deepagents/subagents), [human-in-the-loop](https://docs.langchain.com/oss/python/deepagents/human-in-the-loop), [customization](https://docs.langchain.com/oss/python/deepagents/customization), [changelog](https://github.com/langchain-ai/deepagents/blob/main/libs/deepagents/CHANGELOG.md). Open SWE uses middleware for behaviors the harness must guarantee ([LangChain](https://www.langchain.com/blog/open-swe-an-open-source-framework-for-internal-coding-agents)).
- **Models:** `ChatOpenRouter` in `langchain-openrouter` ([docs](https://docs.langchain.com/oss/python/integrations/chat/openrouter)). Sonnet 5.5 pricing ([OpenRouter](https://openrouter.ai/anthropic/claude-sonnet-5.5)). The Cursor SDK runs Cursor's agents with a Cursor key, not raw model calls ([Cursor docs](https://cursor.com/docs/sdk/python)).
- **Durable state outside the conversation:** Anthropic's harnesses used feature lists, progress files and git to hand off between sessions. Compaction alone wasn't enough for long runs ([Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents)). → Ledger outside the conversation, injected every call (§4.2).

### Platform facts (checked 7 Dec 2026)
- **Vercel:** [WebSockets](https://vercel.com/docs/functions/websockets) (pinned to one instance, closes at max duration), GA in [Oct 2026](https://community.vercel.com/t/vercel-weekly-october-26-2026/51439); [Next.js WebSocket caveat](https://ably.com/vercel/vercel-websockets-vs-ably); [Daemons public beta](https://vercel.com/changelog/vercel-daemons-is-now-in-public-beta); [container runtime beta](https://vercel.com/docs/deployment-types/docker); [background workers](https://vercel.com/docs/background-workers).
- **Workflow SDK** [Postgres World](https://useworkflow.dev/worlds/postgres): self-hosted, needs a long-lived worker, not used on Vercel.
- **Neon:** [in the Vercel CLI](https://neon.com/blog/neon-skills-landed-in-the-vercel-cli), [preview branches](https://neon.com/docs/guides/neon-managed-vercel-integration).
- **Fly:** [launch + Managed Postgres + release_command](https://fly.io/web-app-with-postgres/), [changelog: Managed Postgres in the Machines API](https://fly.io/changelog.md), [HA Postgres for $4/month](https://fly.io/changelog/highly-available-managed-postgres-for-4-a-month.md).
- **Railway:** [signups paused, Oct 2026](https://uptimerobot.com/is-it-down/railway/2026-10-26/), [Feb 2026 incident](https://blog.railway.com/p/incident-report-february-11-2026).
- **Auth.js → Better Auth** ([announcement](https://better-auth.com/blog/authjs-joins-better-auth)).
- **MinIO archived** ([repo](https://github.com/minio/minio), [local S3 options](https://encore.dev/articles/run-s3-locally)).
- **Textual** application mode and text selection ([FAQ](https://textual.textualize.io/FAQ)).
