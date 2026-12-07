"""Phase 1 end-to-end in a real pty: profile, stack, tools, steering, Esc, /cost, resume.
Uses real (cheap) models; costs about a cent. Run: uv run python tests/e2e_phase1.py
"""
import os, re, sys, tempfile, time
import pexpect

tmp = tempfile.mkdtemp(prefix="ab-e2e-")
env = {**os.environ, "APPBUILDER_HOME": f"{tmp}/home", "APPBUILDER_PROJECTS": f"{tmp}/projects", "TERM": "xterm-256color", "COLUMNS": "140", "LINES": "40"}
log = open(f"{tmp}/session.log", "w")
results = {}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

def spawn(*args):
    c = pexpect.spawn("uv", ["run", "appbuilder", *args], env=env, encoding="utf-8", timeout=240, dimensions=(40, 140))
    c.logfile_read = log
    return c

def expect(c, pattern, name, timeout=240):
    try:
        c.expect(pattern, timeout=timeout)
        results[name] = True
    except (pexpect.TIMEOUT, pexpect.EOF):
        results[name] = False
        print(f"FAIL {name}; tail:\n" + ANSI.sub("", (c.before or "")[-1500:]))
    return results[name]

c = spawn("new", "e2e demo")
expect(c, "How do you want to work", "profile screen on first run")
c.sendline("1")
expect(c, "stack healthy", "stack up with boot gate", 400)
expect(c, "›", "prompt ready")
c.sendline("List the files in /app/src/app, then check the services' health. Be brief.")
time.sleep(1.5)
c.sendline("Also give me the preview URL.")
expect(c, "queued", "typing during a run queues steering")
expect(c, "steering applied", "steering applied at a safe point")
expect(c, r"this turn", "turn finished with cost line")
out1 = ANSI.sub("", c.before or "")
results["preview URL reported"] = "localhost:" in out1 or "localhost:" in ANSI.sub("", open(f"{tmp}/session.log").read())

c.sendline("Read every file under /app/src one at a time and summarise each in one line.")
expect(c, "⏺", "second run started a tool call", 120)
c.send("\x1b")
expect(c, "interrupted", "Esc interrupts the run")
c.sendline("/cost")
expect(c, "project ·", "/cost shows spend by phase and model")
c.sendline("/status")
expect(c, "web", "/status shows services")
c.sendline("/quit")
expect(c, "Resume with", "/quit keeps the project")
c.close()

c = spawn("resume", "e2e-demo")
expect(c, "stack healthy", "resume re-runs the boot gate", 400)
expect(c, "resumed", "resume shows the last reply")
c.sendline("/quit")
expect(c, "Resume with", "second quit")
c.close()

# cost + key isolation evidence from the trace
import json, glob
cost_rows = [json.loads(l) for l in open(glob.glob(f"{tmp}/projects/e2e-demo/.harness/cost.jsonl")[0])]
total = sum(r.get("usd") or 0 for r in cost_rows)
models = sorted({r.get("model") for r in cost_rows})
print(f"model calls={len(cost_rows)} total=${total:.4f} models={models}")
trace_text = "".join(open(p).read() for p in glob.glob(f"{tmp}/projects/e2e-demo/.harness/runs/*/trace.jsonl"))
results["no key in traces"] = "sk-or-v1-" not in trace_text
os.system(f"docker compose -p ab-e2e-demo -f {tmp}/projects/e2e-demo/compose.yaml down -v >/dev/null 2>&1")
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
print("log:", f"{tmp}/session.log")
sys.exit(0 if all(results.values()) else 1)
