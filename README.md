# appbuilder

A terminal app builder on the deepagents Python SDK. You describe a full-stack web app; it plans it with you, builds it in a sandboxed container, proves it works with checks the builder can't edit, previews it locally, and deploys it when you ask.

It is scored on two things, and most of the code exists for them:

- **Intent** — working out what you actually want from what you typed.
- **Verification** — checking that what was built actually works, not that it compiles or that the agent says so.

Design: [docs/design-brief.md](docs/design-brief.md) · runtime mechanics: [docs/runtime-addendum.md](docs/runtime-addendum.md) · build plan: [docs/build-plan.md](docs/build-plan.md) · what each phase shipped and measured: [docs/progress.md](docs/progress.md) · findings F1–F18: [docs/phase0-findings.md](docs/phase0-findings.md).

## Setup

- macOS with Docker (OrbStack recommended on 8 GB machines), [uv](https://docs.astral.sh/uv/), Python 3.13 (uv installs it).
- An OpenRouter key in `.env` at the repo root (or `~/.appbuilder/.env`):

  ```
  OPENROUTER_API_KEY=sk-or-v1-…
  ```

  The key is read by the harness process only; it never reaches a container.
- For deploys: `~/.appbuilder/deploy.env` with `FLY_API_TOKEN` and/or `VERCEL_TOKEN`, and `NEON_API_KEY`.

```bash
uv sync
uv run appbuilder new my-app
```

The first run asks how you want to work (developer or product terms). Generated projects live in `~/appbuilder-projects/<name>/`.

## Using it

```
› build me a habit tracker for my team
◆ plan mode — nothing is built until you approve
8 open decisions → behavior test: 5 worth asking, 0 recorded as assumptions, 3 offered as optional extras
```

1. **Plan mode.** Questions one at a time, the recommended answer marked (Enter takes it). Then the plan card: what you asked for, your answers, assumptions you can edit or reject, optional extras (none selected), design directions, the reference expansion for "like X", and the pages. `approve` writes the intent ledger and the UI contract.
2. **Build.** Checks are written from the ledger before code exists and frozen by hash. The builder works in the project's container; the verifier runs every layer; the turn can't finish until the gate passes. You get a results table and a decision report (what changed that you didn't ask for, with `/revert N`).
3. **Edits.** "make it blue" is resolved against the ledger, the last change and the pages, echoed back in one line, and held to its declared scope.
4. **Deploy.** `/deploy`: operational card → pre-deploy gate → preview with its own database branch → smoke test → your approval → production → smoke test.

Type while it works to steer it; Esc interrupts.

| Command | What it does |
|---|---|
| `/plan <request>` · `/plan` | plan a new feature · show the approved plan |
| `/intent` | the intent ledger (approved, proposed, deferred, rejected, with history) |
| `/checks` | the latest verification results with evidence |
| `/decisions` · `/revert N` | the last decision report · revert an unrequested change |
| `/explore` · `/judge` | exploring verifier · advisory screenshot judge |
| `/undo` | revert the last turn |
| `/preview` · `/status` | boot-gated preview URL · services and git state |
| `/deploy` | preview → approval → production |
| `/cost` · `/settings` · `/profile` | spend by turn/role/phase/model · models, cap, timer · how it talks to you |

Other entry points: `appbuilder resume [name]`, `appbuilder list`, `appbuilder import <path>` (existing Next.js repo: compatibility check, then a behavior baseline before anything changes).

## How it works

```
you ─► terminal UI ─► Plan mode: intent agent → behavior test (separate model) → plan card → ledger + contract
                  └─► orchestrator ─► verifier_author (checks before code) ─► builder (sandbox) ─► verifier (gate)
                                    middleware: ledger injection · scope guard · done gate · escalation · budget · cost
                  after the turn: commit → decision report (independent reviewer) → explorer + screenshot judge
```

- **The harness owns the truth.** The intent ledger is event-sourced and changed only through typed operations; agents can propose, never approve. Checks are hashed; the builder can't read hidden variants and can't write checks; the verifier can't write app code. Enforced by filesystem permissions and by what each container mounts, not by prompts.
- **"Done" is a gate.** Verdict at the current commit, every approved entry has a passing check (and its hidden variants), hashes intact, full regression green, boot/runtime clean, static green, no stubs outside deferred work.
- **Asking is a stage.** A separate model judges whether each open question is in scope and would produce observably different apps; only those are asked. Everything else becomes a visible, editable assumption or an opt-in extra.

Source map: `src/appbuilder/` — `intent.py` / `plancard.py` (Plan mode), `ledger.py`, `orchestrator.py`, `builder.py`, `verifier.py` / `checks.py` (gate and runner), `scope.py` / `review.py` (edits and decision reports), `explorer.py` (exploring verifier and judge), `escalate.py`, `kits.py` (power features), `deploy/` (targets, journal, flow), `importer.py`, `sandbox.py` / `guards.py` / `supervise.py` (container execution, locks, loop detection, supervision), `trace.py` / `models.py` (tracing, cost, caching, retries), `ui.py` / `cli.py`.

## Tests and measurement

```bash
uv run pytest                                   # 60 unit tests, ~25s, no Docker, no model calls
uv run python tests/integration_phase3.py      # sandbox against a real stack (Docker, $0)
uv run python tests/integration_phase7.py      # hidden variants, explorer probes, screenshots (Docker, $0)
uv run python tests/integration_phase8.py      # production image, one-off migrations, smoke test (Docker, $0)
uv run python tests/integration_phase9.py      # uploads, email, background jobs kits (Docker, $0)
uv run python tests/integration_realtime.py    # realtime kit: NOTIFY → SSE, reconnect + refetch (Docker, $0)
uv run python tests/e2e_plan.py                 # Plan mode in a real terminal (~$0.002)
uv run python tests/e2e_phase4.py               # full build + injected regression (~$0.06)
uv run python tests/live_import.py              # import + behavior baseline catches a broken behavior (~$0.003)
template/selftest.sh                            # the golden template's own checks

uv run python -m appbuilder.evals_intent        # question recall/precision on the optimisation set (~$0.03)
uv run python -m appbuilder.evals_bugs          # seeded-bug detection + clean-app false positives ($0)
uv run python -m appbuilder.evals_claims        # claims of success vs evidence, from traces ($0)
```

Every model call is also written to `~/.appbuilder/cost.jsonl`. Results go to `evals/results/`.

## Status

Every phase of the plan is built. Headline numbers (details and spend per phase in [docs/progress.md](docs/progress.md)):

- **Verification:** seeded-bug campaign **8/8 detected, 0/3 clean runs falsely flagged** ($0); the explorer found a real bug in the template; the import baseline caught a broken existing behavior.
- **Intent:** optimisation-set baseline recall 0.55, precision 0.37; the in-scope rule cut one case from 12 to 5 questions. Open problem: questions on fully specified prompts (target 0).
- **Kits:** uploads, email, background jobs and realtime verified live; payments needs a Stripe test key.
- **Deploy:** production image, migrations, smoke test and cleanup verified locally.

Not yet exercised for real: deploys to Fly/Vercel/Neon (no accounts yet), Stripe payments (no test key), the paid evaluation runs (build-level ablations, repeated intent runs, model-written bugs; about $18 in total) and the one-time holdout run (waiting for the user's holdout prompts).
