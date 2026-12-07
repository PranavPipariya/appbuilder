"""Realtime kit plumbing against a real stack: SSE + Postgres LISTEN/NOTIFY to two clients, and a
client that reconnects still converges (the database is the source of truth). No model calls."""
import json, shutil, subprocess, tempfile, time
from pathlib import Path
from appbuilder.workspace import Project
from appbuilder.stack import Stack, _run

root = Path(tempfile.mkdtemp(prefix="ab-rt-", dir=Path.home() / "appbuilder-projects"))
p = Project.create("rt", root=root); s = Stack(p); results = {}
def put_file(rel, content):
    subprocess.run(["docker", "exec", "-i", s.container("web"), "sh", "-c", f"mkdir -p $(dirname /app/{rel}) && cat > /app/{rel}"], input=content, text=True, check=True)
try:
    s.up()
    put_file("src/app/api/events/route.ts", '''import { Client } from "pg";
export async function GET(req: Request) {
  const client = new Client({ connectionString: process.env.DATABASE_URL });
  await client.connect();
  await client.query("LISTEN app_events");
  const stream = new ReadableStream({
    start(controller) {
      const enc = new TextEncoder();
      const send = (s: string) => controller.enqueue(enc.encode(s));
      send(":connected\\n\\n");
      client.on("notification", (n) => send(`data: ${n.payload}\\n\\n`));
      const t = setInterval(() => send(":keepalive\\n\\n"), 15000);
      req.signal.addEventListener("abort", () => { clearInterval(t); client.end(); try { controller.close(); } catch {} });
    },
  });
  return new Response(stream, { headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", Connection: "keep-alive" } });
}
''')
    put_file("src/app/api/ping/route.ts", '''import { connection } from "next/server";
import { pool } from "@/db";
export async function POST(req: Request) {
  const { n } = await req.json();
  await pool.query("CREATE TABLE IF NOT EXISTS rt_counter (id int primary key, n int)");
  await pool.query("INSERT INTO rt_counter VALUES (1, $1) ON CONFLICT (id) DO UPDATE SET n = $1", [n]);
  await pool.query("SELECT pg_notify('app_events', $1)", [JSON.stringify({ n })]);
  return Response.json({ ok: true });
}
export async function GET() {
  await connection();
  const r = await pool.query("SELECT n FROM rt_counter WHERE id = 1").catch(() => ({ rows: [] as { n: number }[] }));
  return Response.json({ n: r.rows[0]?.n ?? null });
}
''')
    time.sleep(3)
    js = r'''(async () => {
  const b = process.env.APP_URL;
  async function listen(tag, ms) {
    const ctrl = new AbortController(); const got = [];
    const res = await fetch(b + "/api/events", { signal: ctrl.signal });
    const reader = res.body.getReader(); const dec = new TextDecoder();
    const done = (async () => { try { for (;;) { const { value, done } = await reader.read(); if (done) break;
      for (const line of dec.decode(value).split("\n")) if (line.startsWith("data: ")) got.push(JSON.parse(line.slice(6)).n); } } catch {} })();
    setTimeout(() => ctrl.abort(), ms);
    return { got, done };
  }
  await fetch(b + "/api/events").then(r => r.body.cancel()).catch(() => {});  // warm the route
  const A = await listen("A", 6000), B = await listen("B", 2500);
  await new Promise(r => setTimeout(r, 800));
  const t0 = Date.now(); await fetch(b + "/api/ping", { method: "POST", body: JSON.stringify({ n: 1 }) });
  await new Promise(r => setTimeout(r, 1500));
  const latency = Date.now() - t0;
  await new Promise(r => setTimeout(r, 1500));            // B's connection has dropped by now
  await fetch(b + "/api/ping", { method: "POST", body: JSON.stringify({ n: 2 }) });  // B misses this event
  await new Promise(r => setTimeout(r, 800));
  const B2 = await listen("B2", 1500);                      // B reconnects…
  const refetched = (await (await fetch(b + "/api/ping")).json()).n;  // …and refetches current state
  await A.done; await B.done; await B2.done;
  console.log(JSON.stringify({ A: A.got, B: B.got, refetched, latency }));
})();'''
    out = _run(["docker", "exec", s.container("runner"), "node", "-e", js], check=False, timeout=120)
    print("realtime:", out.stdout.strip()[-200:], "| stderr:", out.stderr.strip()[-900:])
    if not out.stdout.strip():
        print("WEB LOGS:\n" + "\n".join(l for l in s.logs("web", 80).splitlines() if "rror" in l or "⨯" in l)[-2500:])
    r = json.loads(out.stdout.strip().splitlines()[-1])
    results["action reaches both live clients via NOTIFY → SSE"] = r["A"][:1] == [1] and r["B"] == [1]
    results["A keeps receiving while B is disconnected"] = r["A"] == [1, 2]
    results["reconnecting client converges by refetching the database"] = r["refetched"] == 2
finally:
    s.down(volumes=True); shutil.rmtree(root)
for k, v in results.items():
    print(("PASS" if v else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
