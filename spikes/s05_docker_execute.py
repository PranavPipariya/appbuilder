"""Spikes 5 + 13 (A#6): execute inside a container via `docker exec`, with timeouts that
kill the whole process tree, wired into deepagents as a SandboxBackendProtocol.
Also checks that a secret in the harness's environment is unreachable from the container.
"""

import os
import shlex
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.backends.protocol import ExecuteResponse, SandboxBackendProtocol
from langchain_core.messages import ToolMessage

from _fake import ScriptedModel, ai, call

IMAGE = "node:26-bookworm-slim"
FAKE_KEY = "sk-or-v1-SPIKEFAKE" + uuid.uuid4().hex
os.environ["OPENROUTER_API_KEY"] = FAKE_KEY  # the harness process holds it


class DockerSandbox(FilesystemBackend, SandboxBackendProtocol):
    """Files via the host-side bind mount; commands via docker exec in the container."""

    def __init__(self, container: str, app_dir: Path) -> None:
        super().__init__(root_dir=app_dir, virtual_mode=True)
        self.container = container

    @property
    def id(self) -> str:
        return self.container

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        timeout = timeout or 120
        tag = uuid.uuid4().hex[:8]
        pidfile = f"/tmp/exec-{tag}.pid"
        # setsid makes the command a process-group leader so the whole tree can be killed
        inner = f"echo $$ > {pidfile}; exec bash -lc {shlex.quote(command)}"
        argv = ["docker", "exec", "-w", "/app", self.container, "setsid", "-w", "bash", "-c", inner]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]})
            out = (p.stdout + p.stderr)[-20000:]
            return ExecuteResponse(output=out, exit_code=p.returncode, truncated=False)
        except subprocess.TimeoutExpired as e:
            subprocess.run(["docker", "exec", self.container, "bash", "-c", f"kill -KILL -- -$(cat {pidfile}) 2>/dev/null; rm -f {pidfile}"], capture_output=True)
            tail = "\n".join(((e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")).splitlines()[-40:])
            return ExecuteResponse(output=f"timed out after {timeout}s; process tree killed\nlast lines:\n{tail}", exit_code=124, truncated=True)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


app = Path(tempfile.mkdtemp(prefix="s05-app-"))
(app / "hello.txt").write_text("from host")
name = f"s05-{uuid.uuid4().hex[:6]}"
r = sh("docker", "run", "-d", "--name", name, "--memory", "512m", "--pids-limit", "256",
       "-v", f"{app}:/app", IMAGE, "sleep", "infinity")
assert r.returncode == 0, r.stderr
results = {}
try:
    sb = DockerSandbox(name, app)

    res = sb.execute("cat /app/hello.txt && uname -m && node --version")
    print("exec:", res.output.strip().replace("\n", " | "))
    results["command runs in container (arm64, node 26)"] = res.exit_code == 0 and "aarch64" in res.output and "from host" in res.output

    t0 = time.time()
    res = sb.execute("sleep 300 & sleep 300 & echo started; wait", timeout=3)
    dt = time.time() - t0
    left = sh("docker", "exec", name, "bash", "-c", "for p in /proc/[0-9]*; do cat $p/cmdline 2>/dev/null | tr '\\0' ' '; echo; done | grep -c '^sleep 300' || true").stdout.strip()
    print(f"timeout: exit={res.exit_code} after {dt:.1f}s, leftover sleeps={left}")
    results["timeout returns structured result"] = res.exit_code == 124 and "timed out after 3s" in res.output
    results["whole process tree killed"] = left == "0"

    env = sh("docker", "exec", name, "env").stdout
    mounts = sh("docker", "inspect", name, "--format", "{{range .Mounts}}{{.Destination}} {{end}}").stdout.split()
    grep = sh("docker", "exec", name, "bash", "-c", f"grep -rl {FAKE_KEY} / --exclude-dir=proc --exclude-dir=sys 2>/dev/null | head -1").stdout.strip()
    print("mounts:", mounts, "| key in env:", FAKE_KEY in env, "| key on fs:", bool(grep))
    results["key not in container env"] = FAKE_KEY not in env
    results["only /app mounted"] = mounts == ["/app"]
    results["key not on container filesystem"] = grep == ""

    model = ScriptedModel(script=[ai("", call("execute", command="echo agent-ran > /app/out.txt && cat /app/out.txt")), ai("done")])
    agent = create_deep_agent(model=model, backend=sb)
    agent.invoke({"messages": [{"role": "user", "content": "go"}]})
    tm = [m.content for m in model.seen[-1] if isinstance(m, ToolMessage)]
    print("agent execute result:", tm)
    results["deepagents execute tool uses the container"] = (app / "out.txt").read_text().strip() == "agent-ran"
finally:
    sh("docker", "rm", "-f", name)

for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
