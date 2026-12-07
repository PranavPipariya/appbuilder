# Build Plan

How the harness gets built, in order. Sources of truth: [design-brief.md](design-brief.md) (what the harness enforces) and [runtime-addendum.md](runtime-addendum.md) (the runtime machinery). Mechanism numbers like **A#14** refer to the addendum; **§6.4** refers to the brief.

**Scope is the full brief plus the full addendum.** Nothing is cut. Phases set the order, not what's left out.

Every phase ends with: tests passing, a commit, something runnable to show, one decision plus one number for the daily discussion, and **the actual $ spent in that phase** (from the trace).

---

## Decisions made with the user (7 Dec 2026)

| Decision | Detail |
|---|---|
| Docker runtime | OrbStack, 4 GB memory ceiling, 8 CPUs. Host is an 8 GB M2. |
| UI contract | Frozen at plan approval in `/acceptance/contract.json` (routes, accessible names, test ids, seed users), hashed like the checks. The verifier writes specs against it before any code exists. |
| Question timer | Plan mode: no timer, reversible questions prefilled with the recommended answer. Mid-build: configurable (off / 30 / 60 default / 120 / custom), set in `/settings` or per profile; `p` pins a question. |
| Eval prompts: optimisation set | Written in this session, in the style of Lovable/Bolt prompts, stored in the repo. |
| Eval prompts: holdout set | Written **in a separate session**, stored **outside the repo** at `~/appbuilder-evals/holdout/`. The user adds ~5 of their own. Only its hash is recorded in the repo. This session never reads it until the final run. |
| Fully specified prompts | Both sets include fully specified prompts, so the false-positive question rate can be measured. |
| "Decisions that matter" labels | A sample is shown to the user before any score uses them. |
| Simulated user | Answers only what the plan card asks, from its hidden intent. Sometimes answers "you decide". Never volunteers information. |
| Golden template | Features in a generated app come from the ledger only. The template's auth and example CRUD are removed or replaced unless the ledger asks for them. The template's own spec counts toward no ledger entry. |
| Project location | Generated projects live outside the harness repo, in `~/appbuilder-projects/<name>/`. Containers mount only that project's `app/` folder. |
| OpenRouter key | Held by the harness process only. Never passed into a container, never mounted, never reachable from one (tested, see Phase 0 and Phase 1). |
| Model labels | Every metric is labelled with the models that produced it (per role, with version). |
| Models (dev and showcase, decided 7 Dec) | One cheap tier for everything; no Sonnet. Builder, orchestrator, intent: `deepseek/deepseek-v4-flash`. Verifier, explorer, reviewer: `anthropic/claude-haiku-5.5` (different family from the builder; needs our caching middleware). Screenshot judge: `google/gemini-3.6-flash`. Default build cap $2. Expected ~$0.40–0.60 per full build. |
| Screenshot judge | A **vision-capable** model. Built, advisory, marked "uncalibrated" until the user labels 20–30 screenshots. |
| Playwright workers | Capped at 1–2. |
| Cost estimates | Given to the user before Phase 5 and before Phase 11. Actual $ reported per phase. |
| Hand-written bugs | Phase 5 has a slot for 5–10 bugs the user writes by hand, as an independent test of the verifier. |

## Decisions I'm making (tell me if you disagree)

| Decision | Why |
|---|---|
| **Golden template app**, prebuilt into a Docker image with dependencies installed | The builder starts from a known-good Next.js + Drizzle + Better Auth + Playwright toolchain, not an empty folder. Launch failures are the biggest failure class (§12), and installs are the biggest RAM and time cost on this machine. Per the user's edit, its example features are scaffolding, not product: they're removed or replaced unless the ledger asks for them. |
| **Checks are copied into the Playwright container per run, not mounted** | Only `app/` is mounted. The runner verifies hashes, copies the current visible checks (and hidden ones, for the verifier's runs) into the Playwright container, runs them, and copies results out to `/runs`. The builder's container never sees `/hidden`. |
| **One project stack running at a time** | 4 GB VM. Opening a project stops the previous project's stack (state persists in volumes). |
| **Static layer builds in a one-off container next to the dev server** | Revised after measuring (Phase 0, F15): build + dev peaked at 1.7 GB of 4 GB. The supervisor (A#18) pauses dev only if a build would exceed the memory budget. |
| **Container limits** (A#17) | web 1.5 GB, postgres 256 MB, runner 1 GB, others 128–256 MB; pids limit per container. Measured in Phase 0: peak 968 MB web / 409 MB runner with 2 workers. |
| **Workspace hash for loop detection** (A#1) | `git write-tree` against a temporary index (doesn't touch the real index) plus the ledger version. Catches state changes made through `execute`, not only through file tools. |
| **Model fallback keeps family separation** (A#4) | The verifier's fallback is never the builder's model family, or the separation hypothesis silently breaks. |
| **Local S3: SeaweedFS** | Single container, Apache-2.0, actively maintained (§7.2). Verified at setup. |

---

## Phase 0: prove the foundations

**Pin:** `deepagents` (newest stable, exact), `langchain-openrouter`, LangGraph SQLite checkpointer, Python 3.13 via `uv`.

**Spikes** (throwaway scripts under `spikes/`, each with a pass/fail result written to `docs/phase0-findings.md`):
1. `create_deep_agent` + `ChatOpenRouter` with tool calls, on both dev models. **Structured output for the verifier role** (`response_format` with the Verdict schema) on the dev verifier and on the showcase verifier candidates.
2. Subagents in `fork` and `isolated` modes; `response_format` returns.
3. Filesystem permissions per subagent (do they really replace the parent's?).
4. `CompositeBackend` routing for `/app/ /intent/ /acceptance/ /hidden/ /runs/`.
5. A custom `SandboxBackendProtocol` whose `execute` runs `docker exec` in a container.
6. `interrupt_on` + checkpointer: interrupt, persist, resume.
7. v3 streaming projections, enough to drive the UI.
8. Prompt-cache hit rate through OpenRouter with a stable prefix and a dynamic tail (A#10).
9. Parallel tool dispatch really runs in parallel; a lock middleware serializes conflicts (A#14).
10. Forced low-threshold summarization keeps injected state intact (A#8).
11. A >20k-token tool result is offloaded with a readable preview (A#8).
12. Esc mid-tool-call: dangling calls patched, resume works, git state consistent (A#7).
13. **Key isolation:** from inside every container, the OpenRouter key is absent from env, mounts and the filesystem.
14. **Vision:** the screenshot-judge candidate accepts an image and returns structured yes/no rubric answers.

If any primitive is missing or behaves differently from the brief, I bring you the fallback before building on it.

**Images:** confirm every image (app base, Postgres, Playwright, SeaweedFS, Mailpit, stripe-cli, worker) has an **arm64** build.

**Generated-app stack:** pin Next.js, Drizzle + drizzle-kit, Better Auth, Tailwind + shadcn/ui, Playwright, Workflow SDK, Postgres (same major as Neon), SeaweedFS, Mailpit. Build the **golden template**: the toolchain, `data-testid` conventions, a read-only DB role, the compose file, plus example auth and CRUD that exist only to prove the toolchain and are removed or replaced unless the ledger asks for them. Measure real container memory, with Playwright at 1–2 workers, to set the limits.

**Shows:** findings table, template app booting in compose with its own spec green.

## Phase 1: skeleton

- `appbuilder` package and CLI: `new`, `resume`, `list`.
- **Inline UI** (prompt_toolkit + Rich). Prototype first: typing a steering message while output streams above. Status line (phase · ledger · checks · cost · time), Esc interrupt, command router for the brief's command set.
- **Profile screen** on first run, `/profile`.
- **Settings**: models per role, budget cap, question timer, `/settings`. Per-model and per-role settings: reasoning effort, temperature, max output (A#23).
- **Tracing** (A#20): every model call and tool call to per-run JSONL with model versions and settings. CostMeter reads from it: per call, per subagent, per build, per phase, cache-hit rate, cap → pause and ask. Every metric written anywhere carries its model labels.
- **Budgets** (A#2): model-call and tool-call limit middleware as backstops; exits are a clean stop with a status report.
- **Retries and fallback** (A#4, A#24): retry and fallback middleware in the right order, idempotent tools only, `Retry-After` respected, rate limiting surfaced in the status line.
- **Errors as observations** (A#5): one formatter for every tool failure (what failed, key stderr lines, log path, next step).
- **Secret redaction** (A#21): a redactor fed by the known-secrets list, applied to tool output, traces, logs and the UI.
- **Cancel and steering** (A#7): steering queue injected only at safe points; abort reconciles git state.
- **Prompt layout** (A#10): stable prefix first, dynamic tail last.
- **Workspace**: projects in `~/appbuilder-projects/<name>/` with `.harness/` and `app/` (its own git repo); SQLite checkpointer; `/resume` (boot gate before preview).
- **Compose orchestration**: only `app/` is mounted; no harness env is passed through; bring-up, health waits, teardown, one stack at a time. A test asserts the key-isolation rule on every new stack.

**Shows:** a live session with streaming, steering, interrupt, resume and a cost readout.

## Phase 2: intent core

- **Ledger**: typed schema, typed tools only (propose, update_status, flag_conflict, add_history, link_check), append-only event log.
- **Intent subagent** (fork mode, no `execute`, A#12) returning `IntentDraft` (A#11): candidate decisions → reversibility → behavior test → reference expansion (core/stretch) → assumptions → extras → design directions → required API keys → default privacy entry → UI contract → plain-language criteria.
- **Plan card**: questions with recommended answers prefilled, editable assumptions, extras (none preselected), design directions, criteria, deferred items, contract. Edits change ledger entries. Approval writes to the ledger and freezes the contract.
- **Question timer** policy as decided.
- **LedgerInjection** in the dynamic tail.
- **Summarization tuned per role** (A#8).
- **Measurement starts:**
  - I write the optimisation set here, including fully specified prompts.
  - **Before the intent stage is built**, a separate session writes the holdout set to `~/appbuilder-evals/holdout/` (also with fully specified prompts); you add ~5 of your own; only the hash comes back into the repo.
  - "Decisions that matter" labels are drafted, and **you see a sample before any score uses them**.
  - Question precision/recall and false-positive question rate logged, labelled with models.

**Shows:** a vague prompt turning into a plan card; the first question-quality numbers.

## Phase 3: builder in the sandbox

- **Docker `execute` backend** with allow-list and approvals; timeouts with process-tree kill inside the container (A#6).
- **Permissions** from §4.3 enforced by the filesystem layer; **per-role tool sets** (A#12).
- **Concurrency locks** (A#14): reads parallel, per-path write locks, per-container exclusive command classes, results in call order.
- **Edit robustness** (A#15): stale-read rejection, ambiguous-match failure with locations, post-edit format + fast typecheck attached to the result.
- **Tool output shaping** (A#9): build/typecheck/lint return deduplicated `file:line` lists; logs return tail + errors; full logs to `/runs`.
- **Process supervision** (A#18): the harness owns dev server, worker, S3, Mailpit, stripe-cli; agent gets `services.status/restart/logs` and `preview.url()`.
- **Resource limits** (A#17).
- **Project memory** (A#13): an AGENTS.md per project with stack conventions.
- **Loop detection** (A#1): progress-aware fingerprints, edit churn, fix oscillation, escalation ladder.
- **Builder prompt**: stack conventions, roles/labels/test ids, contract compliance, spec-over-tests rule, and **template features are scaffolding: remove or replace them unless the ledger asks for them**.
- **Turns**: one commit per turn, `/undo`, boot gate before preview, steering applied at safe points.

**Shows:** an approved plan built into a running app with a preview URL that only appears after boot passes.

## Phase 4: verifier core

- **Checks before the build**: behavioral, state (read-only DB role) and negative specs compiled from ledger + contract; write-protected and hashed. The template's own spec is not a check and counts toward no ledger entry.
- **Runner** copies checks into the Playwright container per run (1–2 workers) and returns shaped results (A#9): static → boot (non-5xx, no console errors, no failed requests) → end-to-end → data round-trip → stub scan → Potemkin probes (network inspection, click every interactive element). The stub scan also flags template leftovers the ledger didn't ask for.
- **Verdict** via `response_format`, validated; one repair retry; malformed = gate failure (A#22).
- **DoneGate** (§6.4, A#3): all 7 conditions, plus catching completion claims in messages with no tool calls.
- **Regression** every turn.
- **Results table**, `/checks`, evidence in `/runs`.

**Shows:** the results table on a real build, with a red check driving a fix.

## Phase 5: measurement harness

**Before starting:** a cost estimate for the whole phase, for your go-ahead.

- Simulated user with hidden true intent per prompt: answers only what the plan card asks, sometimes says "you decide", never volunteers information.
- Seeded-bug campaign: model-written bugs per class, detection rate per class, false-positive rate on clean apps.
- **Hand-written bug slot:** 5–10 bugs you write yourself, run as an independent test and reported separately from the model-written ones.
- Fixture apps: 10 known-correct, 10 known-broken.
- Claim–evidence gap, flake reruns, loop-detector catches and false positives (A#1).
- Baseline on the optimisation set. The holdout set is not touched here; it runs only in the final run.
- Forced-summarization eval runs check that intent, scope and progress survive (A#8).
- Every number labelled with the models that produced it.

**Shows:** the first verifier detection numbers.

## Phase 6: decision report and edit scope

- Reviewer subagent returning `DecisionReport` (A#11): unrequested changes with revert, deferred and stubbed work, decisions with rejected alternatives; reasonable unrequested changes become `inferred` entries.
- Edit turns: reference resolution order, one-line echo, scope declaration, ScopeGuard, `request_scope_expansion`.
- Corrections update the ledger entry and its check (rewrite, re-hash, history).

## Phase 7: hidden variants, explorer, screenshot judge, escalation

- Hidden variants in `/hidden`, symptom-only feedback to the builder.
- Explorer (no file tools, A#12) returning `ExplorerFindings`: fixed budget, never sees criteria, reproduce twice, triage into bug / drift / proposed entry, reproduced bugs join regression.
- Screenshot judge on a vision-capable model: decomposed yes/no rubric from the chosen design direction, advisory, marked uncalibrated.
- Escalation after 3 failed attempts or a flagged conflict, fed by the oscillation detector.

## Phase 8: deploy

- `DeployTarget` protocol; Neon branch client; **Fly** adapter (same image, `release_command`, process groups, preview app); **Vercel** adapter (CLI, Neon integration, preview as the authoritative environment).
- **Operation journal** (A#19): idempotency key written before every side effect; reconcile on resume; never deploy twice, never leak a preview.
- Operational card on first deploy; pre-deploy gate (full suite, security pass, secret scan, migration dry-run on a Neon branch); preview deploy + non-destructive suite + synthetic user; approval card; production; smoke test; preview teardown; custom domain with DNS/TLS wait.
- Production credentials only on the harness side.

## Phase 9: power features

Each one lands in the template, the builder's guidance and the verifier's check templates (§6.10): background jobs (Workflow SDK, Postgres World worker), realtime (two sessions, forced disconnect), uploads (SeaweedFS, presigned URLs, cross-tenant negative), payments (Stripe test mode, stripe-cli, webhook replay), email (Mailpit locally, production provider chosen after checking current options), third-party APIs (sandbox or visibly deferred). As with auth and CRUD, they're included only when the ledger asks for them.

## Phase 10: repo import

Compatibility check → behavior baseline turned into checks before anything is touched → conventions recorded as `inferred` entries and in the project's AGENTS.md.

## Phase 11: experiments and final run

**Before starting:** a cost estimate for the whole phase, for your go-ahead.

- Intent subagent vs inline (as soon as Phase 5 exists).
- Same vs different verifier model.
- One ablation per component, including tool descriptions (A#16); re-run ablations whenever a model changes (A#23).
- **Final run:** the holdout set is read for the first time and scored once, with model labels.

---

## Ongoing in every phase

- Tool descriptions, argument docs, examples and error messages are versioned prompt (A#16).
- Any failure in a trace that nothing covers gets a new mechanism *and* an eval case.
- Actual $ per phase reported at the phase's end.

## What I need from you, and when

| When | What |
|---|---|
| Phase 0 | OpenRouter key in `~/Desktop/terminalapp/.env` as `OPENROUTER_API_KEY=...` (not in chat) |
| Phase 2 | ~5 holdout prompts of your own, added in the holdout session; review a sample of the decision labels |
| Before Phase 5 | Go-ahead on the cost estimate |
| Phase 5 | 5–10 hand-written bugs |
| Phase 8 | Fly, Vercel and Neon accounts |
| Phase 9 | Stripe test-mode key; email provider account once chosen |
| Before Phase 11 | Go-ahead on the cost estimate |
| Any time | 20–30 screenshot labels to calibrate the judge |
