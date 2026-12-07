## Kit: realtime (SSE + Postgres LISTEN/NOTIFY; the database is the source of truth)

Rules:
- Writes go to Postgres first, then `NOTIFY app_events, '<json with ownerId/teamId and ids only>'` in the same request.
- `GET /api/events` (signed in) is a Server-Sent Events stream: a dedicated `pg` client `LISTEN app_events`, forwards only events the session user may see (check membership server-side), sends a `:keepalive` comment every 15s, and cleans up on abort.
- Clients use `EventSource('/api/events')`, which reconnects on its own; on (re)connect, refetch the current state from the API so nothing is missed while disconnected. Never render from the event payload alone.
- Vercel: each connection ends at the function's max duration — the reconnect + refetch rule covers it.

```ts
// src/app/api/events/route.ts (shape). No `export const dynamic`: Cache Components rejects route segment
// config; a handler that reads the request is dynamic already (use `await connection()` otherwise).
export async function GET(req: Request) {
  const session = await getSession(); if (!session) return new Response("unauthorized", { status: 401 });
  const client = new Client({ connectionString: process.env.DATABASE_URL }); await client.connect(); await client.query("LISTEN app_events");
  const stream = new ReadableStream({ start(controller) {
    const enc = new TextEncoder(); const send = (s: string) => controller.enqueue(enc.encode(s));
    client.on("notification", (n) => { const ev = JSON.parse(n.payload ?? "{}"); if (canSee(session.user.id, ev)) send(`data: ${n.payload}\n\n`); });
    const t = setInterval(() => send(":keepalive\n\n"), 15000);
    req.signal.addEventListener("abort", () => { clearInterval(t); client.end(); controller.close(); });
  } });
  return new Response(stream, { headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", Connection: "keep-alive" } });
}
```

Verification recipe: two browser contexts signed in as users who should both see the item; an action in A appears in B within 3s without reload. Then `await contextB.setOffline(true)`, act in A, `await contextB.setOffline(false)`, and assert B shows the change within 10s (reconnect + refetch). A third user who must not see it never does.
