"""Plan mode end to end in a real pty with real models (~$0.005): first request → plan mode →
questions (Enter = recommended) → plan card edits → approve → ledger + contract → Esc the build.
Run: uv run python tests/e2e_plan.py
"""
import glob, json, os, re, sys, tempfile, time
import pexpect

tmp = tempfile.mkdtemp(prefix="ab-plan-")
os.makedirs(f"{tmp}/home")
open(f"{tmp}/home/profile.json", "w").write('{"kind": "developer", "note": ""}')
env = {**os.environ, "APPBUILDER_HOME": f"{tmp}/home", "APPBUILDER_PROJECTS": f"{tmp}/projects", "TERM": "xterm-256color"}
log = open(f"{tmp}/session.log", "w")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
results = {}

def expect(c, pat, name, timeout=300):
    try:
        i = c.expect(pat, timeout=timeout); results[name] = True; return i
    except (pexpect.TIMEOUT, pexpect.EOF):
        results[name] = False; print(f"FAIL {name}\n" + ANSI.sub("", (c.before or "")[-1200:])); return -1

c = pexpect.spawn("uv", ["run", "appbuilder", "new", "plan demo"], env=env, encoding="utf-8", timeout=300, dimensions=(50, 150))
c.logfile_read = log
expect(c, "stack healthy|preview withheld", "stack up", 600)
expect(c, "›", "prompt")
c.sendline("build me a habit tracker for my team")
expect(c, "plan mode", "first request enters plan mode")
expect(c, "behavior test", "behavior test summary shown", 300)
n_q = 0
while True:
    i = c.expect([r"Enter for the recommended", r"approve, or change something", r"Paste a test key"], timeout=300)
    if i == 0:
        n_q += 1; c.sendline("")
    elif i == 2:
        c.sendline("")
    else:
        break
results["questions asked one at a time"] = n_q >= 1
print(f"questions answered: {n_q}")
c.sendline("-a1"); expect(c, "approve, or change something", "reject assumption accepted")
c.sendline("x1"); expect(c, "approve, or change something", "pick extra accepted")
c.sendline("approve")
expect(c, "plan approved", "plan approved and written")
time.sleep(3)
c.send("\x1b")
expect(c, "interrupted", "build interrupted with Esc", 120)
c.sendline("/intent"); expect(c, "intent ledger", "/intent shows the ledger")
c.sendline("/plan"); expect(c, "approved plan", "/plan shows the approved plan")
c.sendline("/quit"); expect(c, "Resume with", "quit")
c.close()

proj = glob.glob(f"{tmp}/projects/plan-demo")[0]
led = json.load(open(f"{proj}/.harness/intent/ledger.json"))
statuses = {}
for e in led["entries"]:
    statuses.setdefault(e["status"], 0); statuses[e["status"]] += 1
print("ledger:", statuses, "| sources:", sorted({e["source"] for e in led["entries"]}))
contract = json.load(open(f"{proj}/.harness/acceptance/contract.json"))
print("contract routes:", [r["path"] for r in contract["routes"]])
results["ledger has approved and rejected entries"] = statuses.get("approved", 0) > 0 and statuses.get("rejected", 0) > 0
results["privacy entry present"] = any(e["category"] == "privacy" and e["status"] == "approved" for e in led["entries"])
results["contract written with routes"] = len(contract["routes"]) > 0
cost = sum(json.loads(l).get("usd") or 0 for l in open(f"{proj}/.harness/cost.jsonl"))
print(f"cost ${cost:.4f}")
os.system(f"docker compose -p ab-plan-demo -f {proj}/compose.yaml down -v >/dev/null 2>&1")
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
sys.exit(0 if all(results.values()) else 1)
