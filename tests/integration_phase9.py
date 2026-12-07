"""Phase 9 kits against a real stack (no model calls): uploads, email, background jobs.
Run: uv run python tests/integration_phase9.py"""
import json, shutil, subprocess, tempfile, time, urllib.request, urllib.error
from pathlib import Path
from appbuilder.workspace import Project
from appbuilder.stack import Stack, _run
from appbuilder.ledger import Ledger
from appbuilder.kits import enable

root = Path(tempfile.mkdtemp(prefix="ab-p9-", dir=Path.home() / "appbuilder-projects"))
p = Project.create("p9", root=root); s = Stack(p); results = {}
led = Ledger(p.harness / "intent")
for t, st in [("Photos", "Users upload a photo to each note"), ("Invites", "The owner sends an invite email with a join link"),
              ("Reminders", "A daily reminder digest is prepared in the background")]:
    e = led.propose(title=t, statement=st, source="stated", by="intent"); led.set_status(e, "approved", by="user")
print("kits:", enable(p, led))
web = lambda: s.container("web")

def in_web(script, timeout=120):
    return _run(["docker", "exec", "-w", "/app", web(), "node", "-e", script], check=False, timeout=timeout)

def put_file(rel, content):  # new files are created inside the container (F16)
    subprocess.run(["docker", "exec", "-i", web(), "sh", "-c", f"mkdir -p $(dirname /app/{rel}) && cat > /app/{rel}"], input=content, text=True, check=True)

try:
    t0 = time.time(); s.up(progress=lambda m: print("  ..", m)); print(f"stack up {time.time()-t0:.0f}s")
    # ---- uploads
    out = in_web(r'''
const { S3Client, CreateBucketCommand, PutObjectCommand, GetObjectCommand } = require("@aws-sdk/client-s3");
const { getSignedUrl } = require("@aws-sdk/s3-request-presigner");
(async () => {
  const cfg = { region: process.env.S3_REGION, forcePathStyle: true, requestChecksumCalculation: "WHEN_REQUIRED", responseChecksumValidation: "WHEN_REQUIRED", credentials: { accessKeyId: process.env.S3_ACCESS_KEY_ID, secretAccessKey: process.env.S3_SECRET_ACCESS_KEY } };
  const internal = new S3Client({ ...cfg, endpoint: process.env.S3_ENDPOINT });
  const pub = new S3Client({ ...cfg, endpoint: process.env.S3_PUBLIC_ENDPOINT });
  for (let i = 0; i < 20; i++) { try { await internal.send(new CreateBucketCommand({ Bucket: process.env.S3_BUCKET })); break; } catch (e) { if (/BucketAlready/.test(e.name)) break; await new Promise(r => setTimeout(r, 1000)); } }
  const put = await getSignedUrl(pub, new PutObjectCommand({ Bucket: process.env.S3_BUCKET, Key: "u1/a.bin" }), { expiresIn: 300 });
  const get = await getSignedUrl(pub, new GetObjectCommand({ Bucket: process.env.S3_BUCKET, Key: "u1/a.bin" }), { expiresIn: 300 });
  console.log(JSON.stringify({ put, get }));
})().catch(e => { console.log(JSON.stringify({ error: String(e) })); });
''')
    urls = json.loads(out.stdout.strip().splitlines()[-1])
    payload = bytes(range(256)) * 40
    if "put" in urls:
        req = urllib.request.Request(urls["put"], data=payload, method="PUT", headers={"Content-Type": "application/octet-stream"})
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.HTTPError as e:
            print("PUT failed:", e.code, e.read()[:400], "| url params:", urls["put"].split("?")[1][:300])
            raise
        got = urllib.request.urlopen(urls["get"], timeout=30).read()
        results["uploads: presigned PUT/GET from the browser side, bytes match"] = got == payload
    else:
        print("uploads error:", urls); results["uploads: presigned PUT/GET from the browser side, bytes match"] = False
    # ---- email
    out = in_web(r'''
const nodemailer = require("nodemailer");
nodemailer.createTransport(process.env.SMTP_URL).sendMail({ from: process.env.EMAIL_FROM, to: "kit-check@example.test", subject: "Join the team", text: "Open http://localhost/join/abc" })
  .then(i => console.log("sent", i.messageId)).catch(e => console.log("error", String(e)));
''')
    print("email:", out.stdout.strip()[-80:])
    time.sleep(1)
    found = _run(["docker", "exec", s.container("runner"), "node", "-e",
                  'fetch("http://mailpit:8025/api/v1/search?query=to:kit-check@example.test").then(r=>r.json()).then(j=>console.log(j.messages_count, j.messages && j.messages[0] && j.messages[0].Subject))'], check=False)
    print("mailpit:", found.stdout.strip())
    results["email: message captured by Mailpit with the right recipient"] = found.stdout.strip().startswith("1 Join the team")
    # ---- background jobs (Workflow SDK, Postgres World), wired exactly as the kit guide says
    cfg = (p.app / "next.config.ts").read_text()
    cfg = 'import { withWorkflow } from "workflow/next";\n' + cfg.replace("export default nextConfig;", "export default withWorkflow(nextConfig);")
    (p.app / "next.config.ts").write_text(cfg)
    put_file("src/instrumentation.ts", '''export async function register() {
  if (process.env.NEXT_RUNTIME !== "edge" && process.env.WORKFLOW_TARGET_WORLD === "@workflow/world-postgres") {
    const { getWorld } = await import("workflow/runtime");
    const world = await getWorld();
    await world.start?.();
  }
}
''')
    put_file("src/workflows/demo.ts", '''async function double(n: number) {
  "use step";
  return n * 2;
}

export async function demo(n: number) {
  "use workflow";
  const a = await double(n);
  const b = await double(a);
  return { result: b };
}
''')
    put_file("src/app/api/demo-job/route.ts", '''import { getRun, start } from "workflow/api";
import { demo } from "@/workflows/demo";

export async function POST() {
  const run = await start(demo, [5]);
  return Response.json({ runId: run.runId });
}

export async function GET(req: Request) {
  const id = new URL(req.url).searchParams.get("id")!;
  const run = getRun(id);
  const status = await run.status;
  return Response.json({ status, value: status === "completed" ? await run.returnValue : null });
}
''')
    boot = _run(["docker", "exec", "-w", "/app", web(), "pnpm", "exec", "bootstrap"], check=False, timeout=180)
    print("bootstrap:", (boot.stdout + boot.stderr).strip()[-200:])
    s.compose("restart", "web"); s.wait_healthy("web", 300)
    js = r'''(async () => {
  const b = process.env.APP_URL;
  const r = await fetch(b + "/api/demo-job", { method: "POST" }); const t = await r.text();
  let id; try { id = JSON.parse(t).runId; } catch { console.log(JSON.stringify({ error: r.status + " " + t.slice(0, 300) })); return; }
  for (let i = 0; i < 60; i++) {
    const s = await (await fetch(b + "/api/demo-job?id=" + id)).json();
    if (s.status === "completed" || s.status === "failed") { console.log(JSON.stringify(s)); return; }
    await new Promise(r => setTimeout(r, 1000));
  }
  console.log(JSON.stringify({ status: "timeout" }));
})();'''
    out = _run(["docker", "exec", s.container("runner"), "node", "-e", js], check=False, timeout=180)
    print("job:", out.stdout.strip()[-300:])
    try:
        res = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        res = {}
    results["jobs: workflow started from a route ran its steps in the app process and returned"] = res.get("status") == "completed" and res.get("value") == {"result": 20}
    if not results["jobs: workflow started from a route ran its steps in the app process and returned"]:
        print(s.logs("web", 40)[-2500:])
finally:
    s.down(volumes=True); shutil.rmtree(root)
for k, v in results.items():
    print(("PASS" if v else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
