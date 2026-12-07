"""Phase 3 sandbox against a real stack. Run: uv run python tests/integration_phase3.py (no model calls)."""
import asyncio, shutil, tempfile, time
from pathlib import Path
from types import SimpleNamespace
from langchain_core.messages import ToolMessage

from appbuilder.workspace import Project
from appbuilder.stack import Stack
from appbuilder.trace import Tracer
from appbuilder.sandbox import DockerSandbox
from appbuilder.guards import PostEditCheck
from appbuilder.supervise import Supervisor, boot_gate

root = Path(tempfile.mkdtemp(prefix="ab-p3-", dir=Path.home() / "appbuilder-projects"))
results = {}
p = Project.create("p3", root=root)
stack = Stack(p)
try:
    t0 = time.time(); stack.up(progress=lambda m: print("  ..", m)); print(f"stack up in {time.time()-t0:.0f}s")
    approvals = []
    sb = DockerSandbox(p.app, stack.container("web"), p.harness / "runs" / "r1" / "exec",
                       approve=lambda cmd, why: approvals.append((cmd, why)) or False)

    # stale-read protection
    r = sb.edit("/src/app/page.tsx", "Template app", "Habit app")
    results["edit without reading is refused"] = r.error and "read" in r.error
    sb.read("/src/app/page.tsx")
    (p.app / "src/app/page.tsx").write_text((p.app / "src/app/page.tsx").read_text() + "\n// someone else\n")
    r = sb.edit("/src/app/page.tsx", "Template app", "Habit app")
    results["edit after a foreign change is refused"] = r.error and "changed since" in r.error
    sb.read("/src/app/page.tsx")
    results["edit after re-read works"] = sb.edit("/src/app/page.tsx", "Template app", "Habit app").error is None

    # policy, approval, timeout
    results["git commit refused"] = sb.execute("git commit -am x").exit_code == 126
    out = sb.execute("python3 -c 'print(1)'")
    results["unknown command asks for approval; decline respected"] = out.exit_code == 126 and approvals and "declined" in out.output
    t = time.time(); out = sb.execute("sleep 90 & sleep 90 & wait", timeout=3)
    left = sb.run("ps -eo args | grep -c '^sleep 90' || true").output.split("\n")[0].strip()
    results["timeout kills the process tree"] = out.exit_code == 124 and time.time() - t < 15 and left == "0"
    out = sb.execute("pnpm typecheck")
    results["allowed build command runs in container"] = out.exit_code == 0 and "[exit 0]" in out.output

    # post-edit format + typecheck
    pec = PostEditCheck(sb)
    sb.read("/src/server/notes.ts")
    async def edit_with_check(path, old, new):
        req = SimpleNamespace(tool_call={"name": "edit_file", "id": "c1", "args": {"file_path": path, "old_string": old, "new_string": new}})
        async def handler(_):
            r = sb.edit(path, old, new)
            return ToolMessage(content=r.error or f"Edited {path}", tool_call_id="c1", status="error" if r.error else "success")
        return await pec.awrap_tool_call(req, handler)
    msg = asyncio.run(edit_with_check("/src/server/notes.ts", "return db.select()", "const n: number = \"x\";\n  return db.select()"))
    print("post-edit result:", msg.content.replace("\n", " | ")[:240])
    results["post-edit typecheck reports the new error in this file"] = "error(s) in this file" in msg.content and "TS2322" in msg.content
    sb.read("/src/server/notes.ts")
    msg = asyncio.run(edit_with_check("/src/server/notes.ts", "const n: number = \"x\";\n  ", ""))
    results["fixing it reports clean"] = "typecheck: clean" in msg.content

    # boot gate
    b = boot_gate(stack)
    print(b.summary())
    results["boot gate passes on a healthy app"] = b.ok and ("/notes", 200) in [tuple(x) for x in b.routes]
    w = sb.write("/src/app/broken/page.tsx", 'export default function P(){ throw new Error("boom"); }\n')
    results["new file in a new folder is written"] = w.error is None and (p.app / "src/app/broken/page.tsx").exists()
    time.sleep(2)
    b = boot_gate(stack)
    print(b.summary())
    results["boot gate fails on a route that throws"] = not b.ok and any(r == "/broken" and s == 500 for r, s in b.routes)

    # supervisor restart
    sup = Supervisor(stack, Tracer(harness_dir=p.harness))
    results["supervisor restarts web and waits for health"] = "healthy" in asyncio.run(sup.restart("web", "test"))
finally:
    stack.down(volumes=True)
    shutil.rmtree(root)
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
