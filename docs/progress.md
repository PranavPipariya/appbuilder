# Progress log

One entry per phase: what shipped, the decision and the number for the daily discussion, and the actual model spend (from the trace).

## Phase 0 — prove the foundations (7 Dec 2026)

- **Shipped:** exact pins; 14 spikes, all passing; golden template app with images, compose and a self-test (3/3 clean runs).
- **Decision:** prompt caching is a middleware we own; deepagents' built-in caching doesn't activate through OpenRouter.
- **Number:** Haiku call cost $0.00099 → $0.00010 (10×) with one cache marker; 0% → 100% cache hits.
- **Spend:** $0.024.

## Phase 1 — skeleton (7 Dec 2026)

- **Shipped:** `appbuilder new | resume | list`; inline UI (prompt_toolkit + Rich) with a live status line, steering queue, Esc interrupt and the command router; first-run profile screen; settings; per-role model stack (trace → budget → retry → fallback → refusal → cache breakpoints, tool errors as observations, idempotent-only tool retry, call limits); tracing to per-run JSONL with OpenRouter's billed cost per call; per-build budget cap that pauses and asks; secret redaction; project workspaces in `~/appbuilder-projects/` with `app/` as its own git repo; stack bring-up with one-stack-at-a-time, health gate before any preview URL, and a key-isolation assertion on every bring-up; SQLite checkpointer and resume.
- **Tests:** 5 unit tests (`uv run pytest`), and a 16-check end-to-end run in a real pty (`uv run python tests/e2e_phase1.py`) covering profile, boot gate, tool calls, steering applied at a safe point, Esc, /cost, /status, quit and resume. All passing.
- **Decision:** the UI renders completed graph updates (`astream` updates mode) into scrollback and keeps live activity in the status line, rather than streaming tokens, matching brief §8's "finished output in scrollback, small live area". v3 streaming stays available.
- **Number:** a full interactive session (2 turns, 4 model calls, steering + interrupt + resume) cost $0.0007.
- **Spend:** $0.0042 (live middleware check $0.0035 + end-to-end $0.0007).

## Phase 2 — in progress

- **Shipped so far:** eval case format; optimisation set (12 cases, 27 hand-labelled decisions, labels approved by the user); holdout set being written in a separate session outside the repo; event-sourced intent ledger with role-restricted typed tools (agents can't approve, finish or change approved entries; out-of-band edits are detected).
- **Waiting on:** the holdout hash (user's ~5 prompts) before the intent agent is built.

## Phase 3 machinery — built ahead while Phase 2 waits

- **Shipped:** Docker sandbox backend (allow-listed commands, approval for anything else, long-lived processes refused, timeouts and post-command process-group kill, output shaped to errors with full logs on disk), stale-read edit protection with match locations, new files written inside the container (F16), resource locks, progress-aware loop detection + edit churn, post-edit Prettier + incremental typecheck (coalesced), supervisor with restart/backoff, service tools, boot gate over every static route, CPU/memory/pid limits.
- **Tests:** 16 unit tests; 13-check Docker integration (`uv run python tests/integration_phase3.py`). All passing. No model spend.
- **Still to do for Phase 3:** the builder subagent itself (prompt, tools, permissions), one commit per turn and `/undo`, wiring into the session.
