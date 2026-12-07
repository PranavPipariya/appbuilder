"""Background process supervision (A#18) and the boot gate (brief §6.1, §8).

The harness, not the agent, owns long-lived processes. The agent gets status, restart
and logs tools, and a preview URL that only answers once the boot gate has passed:
the container is healthy and every route returns non-5xx, fetched from inside the
project network the way the verifier will see it.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from langchain_core.tools import tool

from .stack import Stack, _run
from .trace import Tracer

ROUTE_FILE = re.compile(r"^(page|route)\.(t|j)sx?$")


def discover_routes(app_dir: Path) -> tuple[list[str], list[str]]:
    """Static routes from the App Router tree, and the dynamic ones that need params."""
    root = app_dir / "src" / "app"
    static, dynamic = set(), set()
    if not root.exists():
        return [], []
    for f in root.rglob("*"):
        if not ROUTE_FILE.match(f.name):
            continue
        parts = [p for p in f.parent.relative_to(root).parts if not (p.startswith("(") and p.endswith(")")) and not p.startswith("@")]
        route = "/" + "/".join(parts)
        (dynamic if any(p.startswith("[") for p in parts) else static).add(route)
    return sorted(static), sorted(dynamic)


@dataclass
class BootResult:
    ok: bool
    healthy: bool
    routes: list[tuple[str, int | str]] = field(default_factory=list)
    skipped_dynamic: list[str] = field(default_factory=list)
    detail: str = ""

    def summary(self) -> str:
        if not self.healthy:
            return f"boot gate FAILED: web container not healthy. {self.detail}"
        bad = [f"{r} → {s}" for r, s in self.routes if not (isinstance(s, int) and s < 500)]
        head = "boot gate passed" if self.ok else f"boot gate FAILED: {len(bad)} route(s) erroring"
        lines = [f"{head} ({len(self.routes)} routes checked)"] + [f"  {b}" for b in bad]
        if self.skipped_dynamic:
            lines.append(f"  (dynamic routes need data, checked later by the e2e layer: {', '.join(self.skipped_dynamic)})")
        return "\n".join(lines)


_FETCH_JS = """
const routes = JSON.parse(process.argv[1]);
(async () => {
  const out = [];
  for (const r of routes) {
    try {
      const res = await fetch(process.env.APP_URL + r, { redirect: "manual", signal: AbortSignal.timeout(60000) });
      out.push([r, res.status]);
    } catch (e) { out.push([r, String(e.cause?.code || e.name || e)]); }
  }
  console.log(JSON.stringify(out));
})();
"""


def boot_gate(stack: Stack) -> BootResult:
    """Healthy container + every static route non-5xx. Also warms routes (Phase 0, F12)."""
    if stack.health("web") != "healthy":
        return BootResult(ok=False, healthy=False, detail=stack.logs("web", 30)[-1500:])
    static, dynamic = discover_routes(stack.project.app)
    p = _run(["docker", "exec", stack.container("runner"), "node", "-e", _FETCH_JS, json.dumps(static)], check=False, timeout=600)
    try:
        routes = [tuple(x) for x in json.loads(p.stdout.strip().splitlines()[-1])]
    except (json.JSONDecodeError, IndexError):
        return BootResult(ok=False, healthy=True, detail=f"route check failed to run: {(p.stderr or p.stdout)[-500:]}")
    ok = all(isinstance(s, int) and s < 500 for _, s in routes)
    return BootResult(ok=ok, healthy=True, routes=routes, skipped_dynamic=dynamic)


class Supervisor:
    """Watches the web service; restarts it with backoff; records events."""

    def __init__(self, stack: Stack, tracer: Tracer, *, interval: float = 10.0, notify: Callable[[str], None] = lambda m: None) -> None:
        self.stack, self.tracer, self.interval, self.notify = stack, tracer, interval, notify
        self.restarts = 0
        self.last_boot: BootResult | None = None
        self._task: asyncio.Task | None = None
        self._paused = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._watch())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _watch(self) -> None:
        backoff, bad = 5.0, 0
        while True:
            await asyncio.sleep(self.interval)
            if self._paused:
                continue
            status = await asyncio.to_thread(self.stack.health, "web")
            if status in ("healthy", "starting"):
                bad, backoff = 0, 5.0
                continue
            bad += 1
            if bad < 2:
                continue
            self.notify(f"web is {status}; restarting (attempt {self.restarts + 1})")
            await self.restart("web", reason=f"health={status}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)

    async def restart(self, service: str, reason: str = "requested") -> str:
        self._paused = True
        try:
            logs = await asyncio.to_thread(self.stack.logs, service, 200)
            self.tracer.write({"type": "service_restart", "role": "harness", "service": service, "reason": reason, "logs_tail": logs[-2000:]})
            self.restarts += 1
            await asyncio.to_thread(self.stack.compose, "restart", service)
            if service == "web":
                await asyncio.to_thread(self.stack.wait_healthy, "web", 240)
            self.last_boot = None
            return f"{service} restarted and healthy"
        except Exception as e:
            return f"{service} restart failed: {e}"
        finally:
            self._paused = False

    async def gate(self) -> BootResult:
        self.last_boot = await asyncio.to_thread(boot_gate, self.stack)
        self.tracer.write({"type": "boot_gate", "role": "harness", "ok": self.last_boot.ok, "routes": self.last_boot.routes})
        return self.last_boot


def service_tools(sup: Supervisor) -> list:
    stack = sup.stack

    @tool
    def services_status() -> dict[str, str]:
        """Health of the project's containers (db, web, runner)."""
        return stack.status()

    @tool
    def services_logs(service: str, tail: int = 80) -> str:
        """The last `tail` log lines of a service: db, web or runner. Use this to diagnose runtime errors."""
        if service not in ("db", "web", "runner"):
            return "Error: service must be one of db, web, runner."
        return "\n".join(stack.logs(service, min(max(tail, 1), 400)).splitlines()[-tail:])

    @tool
    async def services_restart(service: str) -> str:
        """Restart a service (e.g. after changing next.config.ts or env). The dev server hot-reloads code on its own."""
        if service not in ("db", "web"):
            return "Error: only db or web can be restarted."
        return await sup.restart(service, reason="requested by agent")

    @tool
    async def preview_url() -> str:
        """Run the boot gate and return the local preview URL only if it passes."""
        result = await sup.gate()
        if not result.ok:
            return result.summary()
        return f"{result.summary()}\npreview: http://localhost:{stack.project.meta['port']}"

    return [services_status, services_logs, services_restart, preview_url]
