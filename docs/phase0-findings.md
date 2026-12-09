# Phase 0 findings

Checked 7 Dec 2026 against the pinned versions below. Spikes live in `spikes/` and run with `uv run python spikes/<file>` from `spikes/`. Spikes that don't need a model key use `spikes/_fake.py`, a scripted chat model, so they cost nothing and are deterministic.

## Pinned versions

**Harness (Python 3.13.14, uv 0.11.25):** deepagents 0.7.46 (released 7 Dec 2026), langchain 1.5.2, langchain-core 1.9.2, langgraph 1.2.25, langgraph-checkpoint-sqlite 3.1.3, langchain-openrouter 0.3.0, prompt-toolkit 3.0.53, rich 15.0.0, pydantic 2.14.4. Exact pins in `pyproject.toml`, full lock in `uv.lock`.

**Generated-app stack (npm latest on 7 Dec 2026):** Next.js 16.5.0, React 19.3.1, drizzle-orm 0.45.4, drizzle-kit 0.31.11, better-auth 1.7.30, workflow 5.9.0, @workflow/world-postgres 5.5.3, tailwindcss 4.3.5, shadcn 4.24.1, @playwright/test 1.65.2, pg 8.23.1, @aws-sdk/client-s3 3.1185.0, stripe 23.2.0. Node 26.14.0 (current LTS).

**Images, all with arm64 builds:**

| Image | Tag | arm64 |
|---|---|---|
| app base | `node:26-bookworm-slim` | yes |
| Postgres | `postgres:18-alpine` (Neon's default for new projects is 18, per its version policy page updated 20 Nov 2026) | yes |
| Playwright | `mcr.microsoft.com/playwright:v1.65.2-noble` | yes |
| S3 | `chrislusf/seaweedfs:4.56` | yes |
| Mail | `axllent/mailpit:v1.34.1` | yes |
| Stripe | `stripe/stripe-cli:v1.56.0` | yes |

## Spike results

| # | Spike | Result | Notes |
|---|---|---|---|
| 1 | Tool calls + structured Verdict on real models | **PASS** (with F6) | deepagents tool loop works on Haiku 5.5 and DeepSeek V4 Flash (2 tool calls each, correct answer). Verdict schema: `ToolStrategy` works on DeepSeek V4 Flash, GPT-5.6 Terra and Gemini 3.1 Pro; `ProviderStrategy` fails on Terra ("Provider returned error"). |
| 2 | Subagent `fork` vs `isolated`, structured return | **PASS** | Fork sees the parent conversation and gets its own instructions with the task; isolated sees only the task; `ToolStrategy` result reaches the parent as JSON. `fork` is marked beta. |
| 3 | Per-subagent filesystem permissions | **PASS** | Builder: writes `/app`, denied on `/acceptance` writes and `/hidden` reads. Verifier: writes `/acceptance`, reads `/hidden`, denied on `/app` writes. Subagent permissions replace the parent's. |
| 4 | `CompositeBackend` routing | **PASS** | Each prefix lands in its own host directory. |
| 5 | `execute` via `docker exec` as a `SandboxBackendProtocol` | **PASS** | Runs in the container (aarch64, Node 26). Timeout kills the whole process tree. Needed `setsid -w`: plain `setsid` forks and returns immediately, which left processes running. |
| 6 | `interrupt_on` + SQLite checkpointer across a restart | **PASS** | Pauses before the tool runs; a fresh process resumes with approval and the tool runs exactly once. |
| 7 | v3 streaming | **PASS** | Ordered events (`seq`), tool calls from root and subagents, interrupts, `abort()`. v3 is marked experimental. Subagent events arrive under a `tools:<id>` namespace, so the UI maps each `task` call id to its subagent name. |
| 8 | Prompt-cache hit rate through OpenRouter | **PASS** (with F1) | ~10k-token stable prefix, 3 calls each. Haiku 5.5 **without** `cache_control`: 0% hits. **With** one `cache_control` block on the prefix: 100% hits from call 2 (9,882 of 9,897 tokens), cost per call $0.00099 → $0.00010. DeepSeek V4 Flash caches automatically: 97%. |
| 9 | Parallel dispatch + lock middleware | **PASS** | Default dispatch is parallel (two 1s tools took 1.02s) and same-path edits **do race** without locks. A per-path `awrap_tool_call` lock serializes them (2.02s), other paths stay parallel, results keep call order. |
| 10 | Forced low-threshold summarization | **PASS** | Summarization fired; the injected ledger was present on all 11 model calls; evicted history saved to disk. |
| 11 | Large tool result offload | **PASS** | A ~108k-char log became a 1.5k-char path + preview; the model read the tail back with `read_file`. |
| 12 | Esc mid-tool-call | **PASS** | Cancel leaves the state at the dangling call; the next run patches it ("did not complete - no result was recorded"). Git reconciliation is harness code, built in Phase 1. |
| 13 | Key isolation | **PASS** | With the key in the harness process env: not in container env, only `/app` mounted, not found anywhere on the container filesystem. |
| 14 | Vision for the screenshot judge | **PASS** | A generated screenshot with a yes/no rubric via `ToolStrategy`: Haiku 5.5 ($0.0001) and Gemini 3.6 Flash ($0.0017) both answered all three items correctly. Dev judge: Gemini 3.6 Flash (a different family from the builder); Haiku 5.5 as the cheap fallback. |

## Findings that change the build

- **F1. deepagents' prompt caching only activates for `ChatAnthropic`, not `ChatOpenRouter`, and without it Anthropic models get 0% cache hits through OpenRouter.** `langchain-openrouter` passes text blocks with `cache_control` through unchanged, and one marker on the stable prefix gives 100% hits (spike 8): a 10× cost difference per call. Our own caching middleware is required in Phase 1. The CostMeter must also price cache **writes** (Anthropic charges a premium on the first call), which the spike meter doesn't yet.
- **F2. Filesystem permissions don't cover `execute`.** They apply to the built-in file tools only. That's fine for us because the separation is physical as well: the builder's container mounts only `app/`, so its shell can't reach `.harness/` at all. The verifier and explorer get no `execute` into the app container.
- **F3. Without locks, parallel edits to the same file race** (spike 9). The lock middleware is required, not optional.
- **F4. `fork` subagents and v3 streaming are both marked beta/experimental.** We pin exactly. If either changes, the fallbacks are an isolated intent subagent given an explicit conversation digest, and `astream(version="v2", subgraphs=True)`.
- **F5. `docker exec` clients don't kill what they started.** Killing the client on timeout leaves the command running inside the container; the backend has to kill the process group itself.
- **F6. Always set `max_tokens`, and use `ToolStrategy`.** OpenRouter pre-authorizes each request at the model's *maximum* output cost; with a small balance, strong models are refused outright until `max_tokens` is capped. `ToolStrategy` worked on every verifier candidate; `ProviderStrategy` didn't.
- **F7. Credit is the binding constraint.** The account had ~$2.48 left at the start of these spikes (total $21, used $18.52). Phase 0's model spikes cost **$0.024** in total. One Sonnet showcase build (~$6.50) isn't possible on the current balance.
- **F8. pnpm 12 blocks packages published in the last ~24h and ignores dependency build scripts by default.** The template pins `better-auth`/`auth` 1.7.29 (1.7.30 came out on 7 Dec) instead of adding policy exceptions, and allows only `esbuild`'s build script (needed by drizzle-kit). Node 26 no longer bundles corepack, so the image installs `pnpm@12.26.0` explicitly.

## Model choices after Phase 0

Decided with the user on 7 Dec: no Sonnet; one cheap tier for development and showcase.

| Role | Model |
|---|---|
| Builder, orchestrator, intent | `deepseek/deepseek-v4-flash` (automatic caching, 97% in spike 8) |
| Verifier, explorer, reviewer (different family from the builder) | `anthropic/claude-haiku-5.5` (ToolStrategy; caching via our middleware) |
| Screenshot judge (vision) | `google/gemini-3.6-flash` |

## Golden template

`template/` holds the app (`template/app`), its images (`template/docker`), the per-project compose file (`template/compose.yaml`) and its self-test (`template/checks`, run with `template/selftest.sh`).

- **Stack as built:** Next.js 16.5.0 (App Router, Turbopack, Cache Components on), React 19.3.1, Tailwind 4.3.3, Drizzle 0.45.4 + drizzle-kit 0.31.11 with a real first migration, Better Auth 1.7.29 (email + password, schema generated by its CLI), pg 8.23.1, zod 4.6.7, pnpm 12.26.0 on Node 26.14.0.
- **Conventions baked in for the builder:** every user-owned row has `owner_id`; data functions take the owner from the session, never from input; every data operation is also reachable over HTTP (`/api/...`) with the session checked server-side, so negative checks can test it directly; interactive elements carry `data-testid` and labels; forms use `method="post"`.
- **Example features are scaffolding** (notes, auth pages), marked `TEMPLATE EXAMPLE` in the code, and removed or replaced unless the ledger asks for them. The self-test proves the toolchain and counts toward no ledger entry.
- **Runtime:** only `./app` is bind-mounted; `node_modules` and `.next` are named volumes seeded from the image; the read-only Postgres role is created from an inline compose `config`, so no other host folder is mounted. The runner container mounts nothing; checks are copied in per run.
- **Self-test:** 4 checks (data round-trip with a read-only DB assertion, another user can't see the data in the UI or over HTTP, unauthenticated reads/writes rejected, read-only role can't write). **3/3 clean runs pass** after the route warm-up (10.6–13.6s with 2 workers). Before the warm-up, 1 of 2 clean runs failed on cold route compilation.

**Measured memory (peak):**

| Situation | web | runner | db | Total |
|---|---|---|---|---|
| Self-test, 1 worker | 611 MiB | 347 MiB | 26 MiB | ~1.0 GB |
| Self-test, 2 workers | 968 MiB | 409 MiB | 26 MiB | ~1.4 GB |
| `next build` in a one-off container while dev runs | 874 MiB + 802 MiB (build) | idle | 26 MiB | ~1.7 GB, build 12s |

Limits stay at web 1.5 GB, runner 1 GB, db 256 MB.

## More findings that change the build

- **F9. Never name the app service `app` (or `dev`).** Chromium HSTS-upgrades single-label hosts that match preloaded TLDs, so `http://app:3000` fails with an SSL error. The service is `web`.
- **F10. Next.js 16 blocks dev resources requested from another hostname** (`allowedDevOrigins`). Without it the page never hydrates, and an un-hydrated form falls back to a native GET that **put the password in the URL**. The template allows `web` and uses `method="post"`. The verifier gets a standing check: no credentials or form secrets in any URL.
- **F11. Better Auth rejects origins it doesn't trust.** `BETTER_AUTH_URL` is the public URL, `TRUSTED_ORIGINS` adds the verifier's `http://web:3000` locally. In production only the real URL is trusted.
- **F12. Cold route compilation makes first-run checks flaky.** The boot layer must visit every route before the end-to-end layer runs; Playwright's `expect` timeout is 10s as a backstop. This is the first number for the flake-rate metric.
- **F13. A redirect inside a Suspense boundary returns HTTP 200** (the redirect happens in the streamed response). Negative checks for "signed-out users are sent to sign-in" must assert on the browser's final URL, not the status code.
- **F14. Next.js 16.5 writes its own `AGENTS.md` into the app folder.** The harness's per-project memory (A#13) lives in `.harness/`, and the builder is told the Next.js file is framework guidance, not project memory.
- **F15. Building while the dev server runs is fine** (1.7 GB total of 4 GB). The plan's "pause the dev server for the static layer" decision is replaced by "build in a one-off container next to it"; the supervisor pauses dev only if the memory budget would be exceeded.

## Phase 0 cost

Model spend: **$0.024** (spikes 1, 8, 14). Everything else ran on the scripted model or locally.

## Findings from building the Phase 3 sandbox

- **F16. New files created from the host in a new folder are invisible to the dev server.** When a folder and a file are created within milliseconds from macOS, the container's file watcher misses the file and the route stays 404 indefinitely (measured: still 404 after 23s; rewriting the file or touching the layout didn't help; only a dev-server restart did, 15s). Edits to existing files are picked up in ~1.4s, and files created inside the container are seen in ~0.3s. Fix: the sandbox writes **new** files from inside the container; edits to existing files go through the host.
- **F17. Commands could leave background processes behind** (`node server.js &`). The sandbox now kills each command's whole process group when it finishes, not only on timeout. The supervisor is the only owner of long-lived processes.
- **F18. A page that throws returns 500 in Next 16 dev** once the route is visible, so the boot gate's status check catches it. Console errors and failed requests are the Phase 4 runner's job.
- **F19. `FilesystemMiddleware` with `SandboxBackendProtocol` requires every `FilesystemPermission` path to be scoped to a `CompositeBackend` route.** A catch-all rule like `paths=["/**"]` raises `NotImplementedError` because `_all_paths_scoped_to_routes` verifies every rule starts with a route prefix. Keeping `default=SandboxStateBackend(sandbox)` (scratch files in checkpoint state, `execute` delegated to `DockerSandbox`) and scoping all allow/deny rules to the mounted prefixes (`/app/**`, `/intent/**`, `/acceptance/**`, `/hidden/**`, `/runs/**`, `/memory/**`) enforces §4.3 cleanly while keeping `/app/` free of internal deepagents scratch files.
- **F20. Shell fd redirections (`2>&1`, `2>/dev/null`) broke naive `&`-splitting in `sandbox.classify`.** Splitting on `&` turned `2>&1` into a bogus command named `1` and triggered spurious approval interrupts; models also commonly prefix commands with `cd /app && ...` or `pnpm drizzle-kit`. Stripping safe fd redirections before splitting and allowing in-`/app` `cd` + `pnpm <NPX_OK>` eliminated those false approvals.
- **F21. `drizzle-kit generate` fails non-interactively (and exits 0 without writing SQL!) when a single diff both drops an old table and adds a new one.** Removing the template's `note` table and adding a new table in one edit triggers `Error: Interactive prompts require a TTY terminal`. Generating in two steps (add new table → `pnpm db:generate`, then drop `note` → `pnpm db:generate`, or drop first then add) produces real snapshots and SQL migrations with zero prompts. Encoded in `.harness/memory/AGENTS.md` and `BUILDER_PROMPT`.
- **F22. `node_modules` lives in a Docker named volume, not the host bind mount.** Host-side file tools (`read_file`/`glob`/`grep`) cannot see `/app/node_modules`, whereas `execute` inside the container can. Noted in project memory so the builder doesn't loop trying to `read_file` inside `node_modules`.

## Findings from building the Phase 4 verifier

- **F23. `ToolStrategy` sets `tool_choice="required"` — without an explicit finish-tool instruction, repeat-loop guard, and tight per-subagent call cap, `anthropic/claude-haiku-5.5` can spin indefinitely on read-only tools after finishing its work.** Once `verifier_author` finished writing specs and freezing hashes, `tool_choice="required"` prevented a plain-text reply and Haiku looped calling `ledger_view({})` until hitting credit limits. Fix: explicit finish-tool rules in `VERIFIER_AUTHOR_PROMPT` / `VERIFIER_PROMPT`, `VerifierRepeatGuard` blocking repeated identical read-only calls with an in-band directive to invoke `AuthoringResult`/`Verdict`, per-subagent `model_call_limit=15` / `tool_call_limit=40` in `role_stack` (A#2), and restricting `/acceptance/` & `/hidden/` writes to `*.spec.ts` only.
- **F24. `RunReport.format_for_agent()` must expose full 40-char `git_sha` and `workspace_hash`, and `VerdictRecorder` should normalize valid prefixes without masking mismatches.** Truncating SHAs to 12 chars caused verbatim-copied `Verdict` SHAs to fail strict equality checks in `DoneGate` Condition 1.
- **F25. `DoneGate` must latch turn-start approved state (`_turn_had_approved`) and dirty working tree (`dirty_files()`), and check-ID parsing must handle hyphenated suffixes (`AC-01a-a`) and prefer linked/`AC-*` IDs over `I-*` IDs.** Because `VerdictRecorder` promotes `approved` → `done` before the orchestrator's final no-tool-call message, checking only current `approved` entries skipped the final gate evaluation when no files changed during a verify-only turn.


- **F26. Absence assertions race the server.** `expect(errorText).toHaveCount(0)` right after a click passes before the response arrives, so a server error goes unnoticed. Wait for the triggering request and assert its status first. Found by the seeded-bug campaign (7/8 → 8/8 after the fix).
- **F27. AWS SDK v3 adds checksum parameters to presigned uploads by default**; S3-compatible stores reject them (400). Set `requestChecksumCalculation` / `responseChecksumValidation` to `"WHEN_REQUIRED"`.
- **F28. Route segment config (`export const dynamic`, `revalidate`) is a compile error under Cache Components.** Route handlers that read the request are dynamic already; use `await connection()` otherwise. Found by the realtime kit's live check; now a builder rule.
- **F29. Parallel tool calls share counters.** Three `run_probe` calls in one model turn ran in parallel and all read the probe counter before any incremented it, so all three were `P1`. Allocate ids under a lock. (Same family as F3.)

## Findings from real use (8–9 Dec 2026)

These came from the user's own builds and the first from-scratch runs, not from planned tests.

- **F30. A reasoning model that hides its reasoning looks frozen.** DeepSeek V4 Flash thought for 18–26 s before the first visible token, and Plan mode showed nothing. Streaming the reasoning (`reasoning={"exclude": False}`) puts text on screen within about 1 s.
- **F31. The planner's reasoning can eat the whole output budget.** It used 6,675 of 8,000 tokens, cut the answer off and forced a second call (~95 s of model time for one plan). The planner now gets 16,000.
- **F32. Test ids guessed before the code exists are brittle.** The user's first build escalated because the contract said `section-want-to-read` and the app built `section-want_to_read` from data; the app worked. Two more causes in the same build: a `next build` prerender error that only shows in production, and check ids named after ledger entries (`I-03`) that the author never linked.
- **F33. Serial test files turn one failure into many.** A check file in serial mode made 1 real failure into 16 (15 "did not run", scored as failures). Escalation then asked the user to defer a requirement whose test had never run. Serial mode and fixed accounts are now refused when a check is written; tests that didn't run are `skipped` and don't count as attempts.
- **F34. Nobody created the contract's seed users.** The planner listed `alice@test.com` and `bob@test.com`, the checks signed in as them, and the builder kept writing seed scripts to make them exist. Every check now signs up its own fresh users.
- **F35. Approval prompts inside the sandbox cost time and buy no safety.** The container holds no harness secrets, so asking about `node scripts/x.mjs` mid-build protects nothing. Commands now run unless the policy refuses them (git writes, writes outside `/app`, broad `rm`, long-lived processes). `ask_before_commands` restores prompts.
- **F36. The exit code sits at the end of shaped output.** The trace kept only the first 300 characters, so passing builds showed as ✗. The exit code is now its own trace field.
- **F37. Verifying against the dev server proves less than it looks.** It tests hot-reloading code and a database the builder has been using, and dev-only errors (a Next.js 16 `Performance.measure` negative-timestamp error) fail real apps. A clean production build on a fresh database took 18 s on a real app. Verification now runs there.
- **F38. `pnpm typecheck` can be killed for memory next to the dev server** (exit 137 in the user's build; the web container is capped at 1.5 GB). A killed typecheck is now rerun alone in a one-off container instead of being reported as a type error.
- **F39. Vercel previews sit behind a Vercel login by default** (Deployment Protection), so they can't be smoke-tested from outside, and only the production URL is shareable. Better Auth on Vercel also needs a public URL: the template falls back to `VERCEL_PROJECT_PRODUCTION_URL` (production) or the deployment URL (previews) when `BETTER_AUTH_URL` isn't set.
- **F40. A test that answers prompts with a fixed reply can loop forever.** An end-to-end test sent a build request that the app routed to Plan mode; the fake user answered "n" to "approve, or change something" for about 8 hours ($0.0017, 2.7 GB of log). End-to-end tests now fail on the first unexpected question and have a hard time limit.
- **F41. Production auth rate-limits sign-ups; dev doesn't.** Better Auth allows 3 sign-ups per 10 s per IP in production. The clean test environment runs a production build, and the tester's privacy check (two users, run twice in parallel) hit it: 3 × 200, then 429, so the check looked flaky. Confirmed by firing 5 sign-ups at the test environment. The template now reads `AUTH_RATE_LIMIT=off`, which only the test environment sets; deployed apps keep the limit. Found within minutes of the first clean-environment run: the dev server would never have shown it.
- **F42. A tester that only knows the pages only tests the pages.** In the first full spec-tester run, the privacy requirement ("the bookmarks API refuses signed-out visitors") got a check on `/api/bookmarks`, and an injected bug in `/api/bookmarks/[id]` (signed-out → 200) went through to a commit. The tester now gets the API routes, with a rule to cover every route and method a privacy requirement is about, using real ids. Under it there is a deterministic floor: every API mutation is called signed out with a made-up id each verification, and a 2xx fails the gate unless an approved requirement says signed-out use is allowed.
- **F43. Hashes must be verified after the tester freezes.** The first verification of a new project has no manifest until the tester writes one, so checking hashes at the start failed an otherwise green run and cost an extra verification. They are now checked again after the tester runs.
- **F44. The newest Claude models reject forced tool calls.** With more credit the checking roles moved off Haiku 5.5. Opus 5.5, Sonnet 5.5 and Fable 5.2 all return 400 "`tool_choice` any/tool not supported", and `ToolStrategy` forces a tool call to get structured answers (F6, F23). Opus 5.5 does accept JSON-schema output, but that path was unreliable through OpenRouter in Phase 0. The checkers (spec tester, verifier, reviewer, explorer, behavior test) now run on **Opus 5** ($5/$25 per M), with Sonnet 5 as fallback; both were verified through the real stack. In that first call Opus 5 correctly judged that a "second user can't see my list" check does not cover "signed-out visitors can't read bookmarks".
- **F45. A planner can contradict the user's own answer.** In the tic-tac-toe plan, the user's answer "anyone with the link can join, no account needed" sat next to the planner's assumption "you must sign in before you can create or join a room". The builder and tester would have fought over it. A consistency check now runs before the plan card, and the user's choices always win over the planner's assumptions.
- **F46. With bring-your-own-key routing, OpenRouter reports $0.** The new account routes DeepSeek through the user's DeepInfra key (`is_byok`), so `cost` is 0 and DeepInfra bills directly. The builder's spend was invisible to the cost log and the spend cap. The tracer now records `cost_details.upstream_inference_cost` when `cost` is 0.
- **F47. A stuck detector must not count normal exploration.** The first version counted the loop guard's first "you're repeating yourself" warnings, so a builder that re-ran a few searches while reading the code was stopped after one minute, before writing anything. Only refusals after a warning count now, and any call that actually runs resets the count.
- **F48. deepagents' virtual filesystem refuses Next.js catch-all routes.** `FilesystemBackend` in virtual mode treats any path *containing* `..` as traversal, so `src/app/api/auth/[...all]/route.ts`, `[...slug]` and `[[...slug]]` could never be written or edited. A builder in the timed game run hit "cannot resolve" on the auth route and concluded it was missing. The sandbox now refuses only a real `..` path segment, and the check that the result stays inside the app folder is unchanged. This is worth reporting upstream.
- **F49. The message after approval told the coordinator to "author the checks first".** That one line, not the model, caused the runs where the coordinator spent minutes trying to write checks before building. It's now mode-aware, and build-first is also enforced in code (`BuildFirst`).
- **F50. An LLM verifier around a deterministic pipeline adds cost and failure, not judgment.** In the timed game run the Opus verifier was asked to verify, spent 30 calls (~$0.90) reading files instead of calling `run_verification`, and returned a malformed verdict. The harness already overrode its verdict with the report. The verifier is now a deepagents `CompiledSubAgent`: a one-step graph that runs the pipeline, builds the verdict from the report and records it through the same `VerdictRecorder`. Opus stays where it judges something (the tester's failure review, the plan check, the decision reviewer). `llm_verifier` restores the old path.
- **F51. Blocking post-write checks cost ~40% of build time.** In the book club build, 25 file writes took 144 s (~6 s each): prettier, `next typegen` and a project-wide `tsc` ran after every write before the builder could move on. Writes now return immediately. One coalesced background typecheck (no typegen, no prettier; lint doesn't use it) runs, and its findings for the files the builder touched ride along with its next tool result.
- **F52. Kit triggers must look for background work, not everyday words.** "Tick my habits off each day" switched on the background-jobs kit, whose services then had to start. The trigger now needs scheduled work (sent at 8am, weekly digest, queues, retries).
- **F53. A tester with free looks and no clock over-explores.** In the user's habit tracker run it looked at pages 59 times and wrote 4 checks in 10+ minutes. It now has about 2 looks per requirement and a 4-minute limit, after which its tools say "time's up". Unfinished requirements are retried next run, never skipped. Verification also fails fast: while a quick layer fails (static, page loads, open API routes), the builder gets those findings immediately and the tester waits for a clean round.
- **F54. The clean environment caught a bug the dev server hid, but slowly.** The builder hand-wrote a migration (`0001_drop_note.sql`, creating `habit` and `tick`) without registering it in Drizzle's journal. The dev database had the tables, so the app worked in dev; a fresh database never got them, so every "add habit" returned 500 in the production copy. The tester spent ~5 minutes writing checks against that broken app before anyone said why. The migrations layer now fails in seconds, naming the cause and the fix, when a `.sql` file isn't in the journal or when a table declared in `src/db/*.ts` is missing after migrating a fresh database. Fail-fast then sends it straight back to the builder.
- **F56. One tester that fails to report must not erase the others' work.** In the habit tracker run, four parallel testers wrote 18 checks. When time ran out, one agent never produced its final report, the exception crashed the whole tester step, and all 18 checks were discarded, so every requirement showed "missing". Each group's failure is now contained: the harness builds that group's report from the checks it actually ran (per requirement, the latest reproducible one), and those still go through the failure review before freezing.
- **F55. Vercel uses the pinned pnpm only with Corepack on.** The template pins `pnpm@12.26.0`; without `ENABLE_EXPERIMENTAL_COREPACK=1`, Vercel picks pnpm 9/10 from `lockfileVersion: '9.0'`, which doesn't understand pnpm 12 settings. The deploy sets it. Node 26 is Vercel's default. A production deploy also returns the public production domain, not the generated deployment URL behind Vercel's login.
