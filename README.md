# appbuilder

A terminal app builder on the deepagents Python SDK. You describe a full-stack web app in your own words; it plans it with you, builds it in a sandboxed container, proves it works by testing it like a user in a clean production copy, and deploys it to a shareable link when you ask.

It is scored on two things, and most of the code exists for them:

- **Intent:** working out what you actually want from what you typed.
- **Verification:** checking that what was built actually works, not that it compiles or that the agent says so.

Docs:
- [design brief](docs/design-brief.md) · [runtime addendum](docs/runtime-addendum.md) · [build plan](docs/build-plan.md);
- [progress log](docs/progress.md): what each phase shipped, measured and cost;
- [findings F1–F49](docs/phase0-findings.md): what broke and what it changed;
- [research on Lovable-class builders](docs/research/app-builders.md).

## Setup

- macOS with Docker (OrbStack recommended on 8 GB machines), [uv](https://docs.astral.sh/uv/), Python 3.13 (uv installs it).
- An OpenRouter key in `.env` at the repo root (or `~/.appbuilder/.env`):

  ```
  OPENROUTER_API_KEY=sk-or-v1-…
  ```

  The key is read by the harness process only; it never reaches a container.
- For deploys, `~/.appbuilder/deploy.env` (see [Deploying](#deploying)).

```bash
uv sync
uv run appbuilder new my-app
```

The first run asks how you want to work (developer or product terms). Projects live in `~/appbuilder-projects/<name>/`.

## Using it

1. **Describe it.** Type what you want in plain words. The planner thinks out loud in the live panel, listing the decisions it finds as it goes.
2. **Answer what matters.** Only decisions that are hard to undo stop and ask, one at a time, with a recommended answer (Enter takes it). Reversible ones become choices on the plan card.
3. **Approve the plan.** The plan card shows:
   - what you asked for;
   - choices made for you;
   - assumptions you can edit or reject;
   - optional extras (none selected);
   - design directions;
   - the pages.

   Before you see it, a checker reads the whole plan for contradictions. Your answers always win over its assumptions; if two of your own answers clash, it asks.
   Edit it with `q1 b`, `x2`, `d2`, `a3: <text>`, `-a3` (`details` shows everything), then type `approve`.
4. **Watch it build.** The pinned panel shows the step (Plan › Build › Verify › Review), who is doing what, files, cost and time. Type to steer it; Esc stops it.
5. **Watch it get tested.** Each verification builds a clean production copy on a fresh database. A tester that sees only your approved plan uses the app like a person and writes a check per requirement. Each check runs twice; what reproduces is frozen, and you get a ✓/✗ line per requirement. "Done" waits on all of it.
6. **Iterate.** Ask for changes ("make the cards bigger", "add tags"). Each change is echoed back in one line, kept to its scope, and verified the same way. Bigger features go through `/plan`.
7. **Ship it.** `/deploy` gives you a public production link.

| Command | What it does |
|---|---|
| `/plan <request>` · `/plan` | plan a new feature · show the approved plan |
| `/intent` | the requirements, with history |
| `/checks` | the latest verification results with evidence |
| `/decisions` · `/revert N` | what changed that you didn't ask for · undo one item |
| `/explore` · `/judge` | exploratory tester · advisory screenshot judge |
| `/undo` | revert the last turn |
| `/preview` · `/status` | local preview link · services and git state |
| `/deploy` | gate → preview → your approval → production link |
| `/cost` · `/settings` · `/profile` · `/verbose` | spend · models and cap · how it talks to you · raw tool calls |

Other entry points: `appbuilder resume [name]`, `appbuilder list`, and `appbuilder import <path>`. Import takes an existing Next.js repo: a compatibility check, then a behavior baseline before anything changes.

## How it works

```
you ─► Plan mode: planner → behavior test (second model) → plan card → requirements ledger
   └─► orchestrator ─► builder (dev sandbox) ─► verifier ─► clean test env (prod build, fresh DB)
                                                          ├─ spec-only tester → frozen UT checks
                                                          └─ static · runtime · signed-out API sweep · all checks · hidden variants
       middleware: ledger injection · scope guard · done gate · escalation · budget · cost
       after the turn: commit → decision report (independent reviewer) → explorer + screenshot judge
```

- **The harness owns the truth.** The ledger is event-sourced and changed only through typed operations; agents propose, never approve. Checks are hashed once frozen. The builder can't write checks or read hidden variants; the tester can't read code; the verifier can't write app code. All of this is enforced by file permissions and by what each container mounts, not by prompts.
- **Environments, not one messy server.**
  - The builder works in a dev sandbox.
  - Verification runs in a clean production build on a fresh database, created for that verification and torn down afterwards.
  - Deploys add a preview and production on real infrastructure.
- **"Done" is a gate:**
  - a verdict at the current code;
  - every approved requirement has a passing check, plus its hidden variant;
  - hashes intact and full regression green;
  - static, build and runtime clean;
  - no signed-out API mutations succeed;
  - no stubs outside deferred work.
- **Asking is a stage.** A separate model judges whether each open question is in scope and would produce visibly different apps; only irreversible ones block.
- **Commands don't ask.** The container is the sandbox and holds no harness secrets. Dangerous commands are refused outright; `ask_before_commands` brings prompts back.

Settings live in `~/.appbuilder/settings.json`. `/settings` changes the spend cap, the question timeout and the model for each role; edit the file for the rest:
- `check_mode`: `spec_tester` (default) or `contract`, the original checks-before-code path;
- `test_env` (default on);
- `ask_before_commands` (default off).

Source map: `src/appbuilder/`:

| Area | Files |
|---|---|
| Plan mode | `intent.py`, `plancard.py` |
| Requirements | `ledger.py` |
| Orchestration and building | `orchestrator.py`, `builder.py` |
| Gate and verification runner | `verifier.py`, `checks.py` |
| Clean environment and spec tester | `testenv.py`, `tester.py` |
| Edits and decision reports | `scope.py`, `review.py` |
| Exploring verifier and judge | `explorer.py` |
| Escalation | `escalate.py` |
| Power features | `kits.py` |
| Deploys (targets, journal, flow) | `deploy/` |
| Repo import | `importer.py` |
| Container execution, locks, loop detection, supervision | `sandbox.py`, `guards.py`, `supervise.py` |
| Tracing, cost, caching, retries | `trace.py`, `models.py` |
| Interface | `ui.py`, `ui_live.py`, `cli.py` |

## Deploying

Vercel works with your own `vercel login`, or with a `VERCEL_TOKEN`. Production needs a Postgres on Neon. Put these in `~/.appbuilder/deploy.env`:

```
NEON_API_KEY=…            # best: console.neon.tech → account settings → API keys
NEON_PROJECT_ID=…         # optional: reuse a project; each app gets an app-<name> branch
DATABASE_URL=…            # or, without an API key: one database for one app
```

With only a `DATABASE_URL` there are no throwaway or preview branches. The migration dry-run is the one already done on a fresh database during verification. The deploy goes straight to production after your approval, and the database is claimed by the first app that deploys to it, so a second app can't clash with it.

`/deploy` runs:
1. a pre-deploy gate: verified at HEAD, security checks green, no committed secrets, and a migration dry-run on a throwaway branch;
2. a preview with its own database branch;
3. your approval;
4. production, then a smoke test with a throwaway user that is removed afterwards.

Vercel puts preview links behind a Vercel login by default. The flow says so instead of pretending the preview passed, and gives you the **public production link**. Fly works with `FLY_API_TOKEN`.

## Tests and measurement

```bash
uv run pytest                                   # 74 unit tests, ~25s, no Docker, no model calls
uv run python tests/e2e_spec_tester.py          # build → clean env → spec tester → injected regression (~$0.06, ~10 min)
uv run python tests/e2e_plan.py                 # Plan mode in a real terminal (~$0.002)
uv run python tests/e2e_phase4.py               # contract-mode build + injected regression (~$0.06)
uv run python tests/integration_phase3.py      # sandbox against a real stack (Docker, $0)
uv run python tests/integration_phase7.py      # hidden variants, explorer probes, screenshots (Docker, $0)
uv run python tests/integration_phase8.py      # production image, one-off migrations, smoke test (Docker, $0)
uv run python tests/integration_phase9.py      # uploads, email, background jobs kits (Docker, $0)
uv run python tests/integration_realtime.py    # realtime kit (Docker, $0)
uv run python tests/live_import.py              # import + behavior baseline (~$0.003)
template/selftest.sh                            # the golden template's own checks

uv run python -m appbuilder.evals_intent        # question recall/precision (~$0.03)
uv run python -m appbuilder.evals_bugs          # seeded-bug detection + false positives ($0)
uv run python -m appbuilder.evals_claims        # claims of success vs evidence ($0)
```

Every model call is written to `~/.appbuilder/cost.jsonl`; eval results go to `evals/results/`.

## Status

**Built:** every phase of the plan, plus the redesign's first step (clean test environment and spec-only tester). Headline numbers (details and spend in [docs/progress.md](docs/progress.md)):

- **Verification:**
  - seeded-bug campaign 8/8 detected, 0/3 clean runs flagged (contract mode, dev server);
  - the explorer found a real bug in the template;
  - the import baseline caught a broken existing behavior;
  - the clean environment found a production-only behavior (F41) on its first run.
- **Intent:** on fully specified prompts, questions dropped from 8.5 to 0.5 after the choices/blocking split, with decision coverage unchanged (0.70 vs 0.68).
- **Kits:** uploads, email, background jobs and realtime verified live.
- **Models:** cheap to make, strong to check. DeepSeek V4 Flash builds, plans and orchestrates; Opus 5 (a different family) does every check: the spec tester, the verifier, the reviewer, the explorer, and the behavior test that decides which questions to ask (F44).
- **Cost:** about $1.5 of logged model spend for the whole project so far. A small build was $0.06–0.35 with cheap checkers; expect roughly $0.5–1.5 with Opus 5 checking.

**Left:**
- **First real deploy:** Vercel login and a `DATABASE_URL` are in place, so the next `/deploy` is the first real one. A `NEON_API_KEY` would add preview branches.
- **Redesign steps 2–5:**
  - rerun the bug campaign against the spec tester (catch rate, false alarms);
  - a preview window (live app, results, history, share link) beside the terminal, which needs a decision against the brief's terminal-only rule;
  - an end-to-end eval: simulated user with a hidden brief, then build, then test, reported as pass^k with cost and time.
- **Paid evals** (~$15–18): build-level ablations, repeated intent runs, model-written bugs, the one-time holdout run. The 13 holdout cases are written and locked; they were written by a separate Claude session, not the user.
- **Payments kit:** needs a Stripe test key.
