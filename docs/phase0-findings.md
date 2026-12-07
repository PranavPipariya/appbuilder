# Phase 0 findings

Checked 7 Dec 2026 against the pinned versions below. Spikes live in `spikes/` and run with `uv run python spikes/<file>` from `spikes/`. Spikes that don't need a model key use `spikes/_fake.py`, a scripted chat model, so they cost nothing and are deterministic.

## Pinned versions

**Harness (Python 3.13.14, uv 0.11.25):** deepagents 0.7.46 (released 7 Dec 2026), langchain 1.5.2, langchain-core 1.9.2, langgraph 1.2.25, langgraph-checkpoint-sqlite 3.1.3, langchain-openrouter 0.3.0, prompt-toolkit 3.0.53, rich 15.0.0, pydantic 2.14.4. Exact pins in `pyproject.toml`, full lock in `uv.lock`.

**Generated-app stack (npm latest on 7 Dec 2026):** Next.js 16.5.0, React 19.3.1, drizzle-orm 0.45.4, drizzle-kit 0.31.11, better-auth 1.7.30, workflow 5.9.0, @workflow/world-postgres 5.5.3, tailwindcss 4.3.5, shadcn 4.24.1, @playwright/test 1.65.2, pg 8.23.1, @aws-sdk/client-s3 3.1185.0, stripe 23.2.0. Node 26.14.0 (current LTS).

**Images, all with arm64 builds:**

| Image | Tag | arm64 |
|---|---|---|
| app base | `node:26-bookworm-slim` | yes |
| Postgres | `postgres:17-alpine` (18 also available; final choice matches Neon's default, checked in the template step) | yes |
| Playwright | `mcr.microsoft.com/playwright:v1.65.2-noble` | yes |
| S3 | `chrislusf/seaweedfs:4.56` | yes |
| Mail | `axllent/mailpit:v1.34.1` | yes |
| Stripe | `stripe/stripe-cli:v1.56.0` | yes |

## Spike results

| # | Spike | Result | Notes |
|---|---|---|---|
| 1 | Tool calls + structured Verdict on real models | **waiting for key** | |
| 2 | Subagent `fork` vs `isolated`, structured return | **PASS** | Fork sees the parent conversation and gets its own instructions with the task; isolated sees only the task; `ToolStrategy` result reaches the parent as JSON. `fork` is marked beta. |
| 3 | Per-subagent filesystem permissions | **PASS** | Builder: writes `/app`, denied on `/acceptance` writes and `/hidden` reads. Verifier: writes `/acceptance`, reads `/hidden`, denied on `/app` writes. Subagent permissions replace the parent's. |
| 4 | `CompositeBackend` routing | **PASS** | Each prefix lands in its own host directory. |
| 5 | `execute` via `docker exec` as a `SandboxBackendProtocol` | **PASS** | Runs in the container (aarch64, Node 26). Timeout kills the whole process tree. Needed `setsid -w`: plain `setsid` forks and returns immediately, which left processes running. |
| 6 | `interrupt_on` + SQLite checkpointer across a restart | **PASS** | Pauses before the tool runs; a fresh process resumes with approval and the tool runs exactly once. |
| 7 | v3 streaming | **PASS** | Ordered events (`seq`), tool calls from root and subagents, interrupts, `abort()`. v3 is marked experimental. Subagent events arrive under a `tools:<id>` namespace, so the UI maps each `task` call id to its subagent name. |
| 8 | Prompt-cache hit rate through OpenRouter | **waiting for key** | See finding F1. |
| 9 | Parallel dispatch + lock middleware | **PASS** | Default dispatch is parallel (two 1s tools took 1.02s) and same-path edits **do race** without locks. A per-path `awrap_tool_call` lock serializes them (2.02s), other paths stay parallel, results keep call order. |
| 10 | Forced low-threshold summarization | **PASS** | Summarization fired; the injected ledger was present on all 11 model calls; evicted history saved to disk. |
| 11 | Large tool result offload | **PASS** | A ~108k-char log became a 1.5k-char path + preview; the model read the tail back with `read_file`. |
| 12 | Esc mid-tool-call | **PASS** | Cancel leaves the state at the dangling call; the next run patches it ("did not complete - no result was recorded"). Git reconciliation is harness code, built in Phase 1. |
| 13 | Key isolation | **PASS** | With the key in the harness process env: not in container env, only `/app` mounted, not found anywhere on the container filesystem. |
| 14 | Vision for the screenshot judge | **waiting for key** | |

## Findings that change the build

- **F1. deepagents' prompt caching only activates for `ChatAnthropic`, not `ChatOpenRouter`.** `langchain-openrouter` passes text blocks with `cache_control` through unchanged, so we write our own small caching middleware that marks breakpoints on the stable prefix for Anthropic models. Spike 8 measures the hit rate once the key is in. Until then the cost estimates assume caching works.
- **F2. Filesystem permissions don't cover `execute`.** They apply to the built-in file tools only. That's fine for us because the separation is physical as well: the builder's container mounts only `app/`, so its shell can't reach `.harness/` at all. The verifier and explorer get no `execute` into the app container.
- **F3. Without locks, parallel edits to the same file race** (spike 9). The lock middleware is required, not optional.
- **F4. `fork` subagents and v3 streaming are both marked beta/experimental.** We pin exactly. If either changes, the fallbacks are an isolated intent subagent given an explicit conversation digest, and `astream(version="v2", subgraphs=True)`.
- **F5. `docker exec` clients don't kill what they started.** Killing the client on timeout leaves the command running inside the container; the backend has to kill the process group itself.
