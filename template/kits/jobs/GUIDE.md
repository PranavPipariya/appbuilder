## Kit: background jobs (Workflow SDK, Postgres World)

Packages: `workflow` and `@workflow/world-postgres` (same major version). Env (dev, already set): `WORKFLOW_TARGET_WORLD="@workflow/world-postgres"`, `WORKFLOW_POSTGRES_URL` (the app database).

Wiring (once):
- `next.config.ts`: `import { withWorkflow } from "workflow/next";` and `export default withWorkflow(nextConfig);` — keep `allowedDevOrigins` and the Turbopack rule.
- `src/instrumentation.ts` (inside `src/`, since the app uses a src directory): in `register()`, if `process.env.NEXT_RUNTIME !== "edge"` and `WORKFLOW_TARGET_WORLD` is the Postgres World, `const { getWorld } = await import("workflow/runtime"); const world = await getWorld(); await world.start?.();` — this process now also runs the workers.
- Tables: add `"db:workflow": "bootstrap"` to package.json scripts (the binary ships with `@workflow/world-postgres`; no download) and run `pnpm db:workflow` after `pnpm db:migrate` (idempotent; also on every deploy).
- If a `proxy.ts` exists, its matcher must exclude `.well-known/workflow/`.

Writing workflows:
- `"use workflow";` as the first line of the workflow function; `"use step";` for steps. Workflows must be deterministic (no I/O, no randomness); do I/O in steps. Steps retry up to 3 times; throw `FatalError` (from "workflow") to stop retrying. Steps return new data rather than mutating inputs.
- Start from a route handler or server action: `import { start } from "workflow/api"; const run = await start(myWorkflow, [args]);` and store `run.runId` on the owning row. Read later with `getRun(id)`: `await run.status`, `await run.returnValue`.
- Record the business outcome in your own table (e.g. `digest.sent_at`), so the UI and checks read the database, not the workflow store.

Deploy: Fly runs a `worker` process group (same image, no `WORKFLOW_POSTGRES_SKIP_WORKERS`) and `web` with `WORKFLOW_POSTGRES_SKIP_WORKERS=1`; Vercel uses the Vercel World automatically (don't start the Postgres World there). The `/.well-known/workflow/v1/flow` endpoint has no auth: restrict it at the edge, never expose it publicly.

Verification recipe: trigger the job from the UI or API, then poll the database via `DB_RO_URL` (up to 30s) until the business row shows completion; for the failure path, trigger with input that makes a step fail fatally and assert the row records the failure and nothing half-done is visible.
