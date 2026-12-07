# Power-feature kits (Phase 9)

A kit is switched on only when the approved ledger asks for its feature. Switching it on:
1. adds the kit's GUIDE (code pattern + rules) to the project's memory, which the builder and the check author both read;
2. enables the kit's compose profile (its local service, if any);
3. tells the check author which verification recipe from brief §6.10 to compile.

| Kit | Local service | Production | Verified by |
|---|---|---|---|
| uploads | SeaweedFS (S3 API) | any S3-compatible store | upload → object exists → bytes match → other user can't fetch it |
| email | Mailpit (SMTP + API) | provider via SMTP_URL | trigger → message in Mailpit with right recipient → its link works |
| jobs | runs inside the app process (Workflow SDK, Postgres World) | Fly: `worker` process group; Vercel: Vercel World | enqueue → poll the database for completion → failure/retry path |
| realtime | — (SSE, Postgres LISTEN/NOTIFY) | same | two sessions: action in A appears in B within 3s; survives a forced disconnect |
| payments | stripe-cli forwards webhooks | Stripe (test mode only) | test-card checkout → webhook → access granted in DB → webhook replay is harmless |
| third_party | — | provider | provider sandbox if it has one; otherwise deferred, visibly |
