"""Tool-level guards for the builder: resource locks (A#14), progress-aware loop detection
and edit churn (A#1), and post-edit format + typecheck feedback (A#15).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import interrupt

from .config import clean_env
from .sandbox import DockerSandbox, classify
from .trace import LOCK_WAIT

READ_TOOLS = {"read_file", "ls", "glob", "grep", "ledger_view", "services_status", "services_logs", "service_logs", "preview_url"}
PATH_TOOLS = {"write_file", "edit_file", "delete"}
EXCLUSIVE_CLASSES = {"install", "migrate", "build"}


# ------------------------------------------------------------------ locks

class _RWLock:
    """Async readers-writer lock: many shared holders, or one exclusive holder."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False

    async def acquire(self, exclusive: bool) -> None:
        async with self._cond:
            if exclusive:
                await self._cond.wait_for(lambda: not self._writer and self._readers == 0)
                self._writer = True
            else:
                await self._cond.wait_for(lambda: not self._writer)
                self._readers += 1

    async def release(self, exclusive: bool) -> None:
        async with self._cond:
            if exclusive:
                self._writer = False
            else:
                self._readers -= 1
            self._cond.notify_all()


class ResourceLocks(AgentMiddleware):
    """Reads run in parallel; edits take a per-path lock; installs, migrations and builds
    take the container exclusively. Results keep the model's call order (LangGraph does that)."""

    def __init__(self) -> None:
        super().__init__()
        self._paths: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._container = _RWLock()
        self._sync_paths: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._sync_container = threading.RLock()

    @property
    def name(self) -> str:
        return "ResourceLocks"

    @staticmethod
    def _plan(tc: dict[str, Any]) -> tuple[str | None, bool | None]:
        name, args = tc["name"], tc.get("args") or {}
        if name in PATH_TOOLS:
            return str(args.get("file_path") or args.get("path") or ""), None
        if name == "execute":
            return None, classify(str(args.get("command", ""))).cls in EXCLUSIVE_CLASSES
        return None, None

    async def awrap_tool_call(self, request, handler):
        path, exclusive = self._plan(request.tool_call)
        t0 = time.perf_counter()
        if path is not None:
            async with self._paths[path]:
                self._record(request, t0)
                return await handler(request)
        if exclusive is not None:
            await self._container.acquire(exclusive)
            self._record(request, t0)
            try:
                return await handler(request)
            finally:
                await self._container.release(exclusive)
        return await handler(request)

    def wrap_tool_call(self, request, handler):
        path, exclusive = self._plan(request.tool_call)
        t0 = time.perf_counter()
        if path is not None:
            with self._sync_paths[path]:
                self._record(request, t0)
                return handler(request)
        if exclusive:
            with self._sync_container:
                self._record(request, t0)
                return handler(request)
        return handler(request)

    @staticmethod
    def _record(request, t0: float) -> None:
        waits = dict(LOCK_WAIT.get())
        waits[request.tool_call.get("id") or ""] = time.perf_counter() - t0
        LOCK_WAIT.set(waits)


# ------------------------------------------------------------------ loop detection

def git_workspace_hash(app_dir: Path) -> str:
    """Tree hash of the working directory (tracked + untracked), without touching the real index."""
    with tempfile.TemporaryDirectory() as td:
        env = clean_env(GIT_INDEX_FILE=os.path.join(td, "index"))
        git = ["git", "-C", str(app_dir)]
        subprocess.run([*git, "read-tree", "HEAD"], env=env, capture_output=True)
        subprocess.run([*git, "add", "-A"], env=env, capture_output=True)
        return subprocess.run([*git, "write-tree"], env=env, capture_output=True, text=True).stdout.strip()


def _norm(args: dict[str, Any]) -> str:
    return json.dumps(args or {}, sort_keys=True, default=str)


def _content(result: Any) -> str:
    if isinstance(result, ToolMessage):
        return result.content if isinstance(result.content, str) else json.dumps(result.content, default=str)
    return str(result)


class LoopGuard(AgentMiddleware):
    """Progress-aware loop detection (A#1).

    A repeat is a loop only when tool, normalized args, result AND workspace (git tree +
    ledger version) all repeat. Polling and verification tools are exempt. The 3rd
    identical call is skipped with a warning; a repeat after the warning pauses for the
    user. Edit churn (one file edited many times with no gate progress) gets a nudge,
    then escalates.
    """

    def __init__(self, workspace_hash: Callable[[], str], *, progress: Callable[[], Any] = lambda: None,
                 window: int = 20, repeats: int = 3, churn_nudge: int = 8, exempt: set[str] | None = None) -> None:
        super().__init__()
        self.workspace_hash, self.progress = workspace_hash, progress
        self.history: deque[tuple[str, str, str]] = deque(maxlen=window)  # (call fp, result hash, workspace hash)
        self.repeats, self.churn_nudge = repeats, churn_nudge
        self.exempt = exempt or {"services_status", "services_logs", "service_logs", "preview_url", "run_checks", "ledger_view"}
        self.warned: set[str] = set()
        self.edits: Counter[str] = Counter()
        self._progress_at_edit: dict[str, Any] = {}
        self.caught: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return "LoopGuard"

    def _fp(self, tc) -> str:
        return hashlib.sha256(f"{tc['name']}|{_norm(tc.get('args'))}".encode()).hexdigest()[:16]

    def _before(self, request) -> ToolMessage | None:
        tc = request.tool_call
        if tc["name"] in self.exempt:
            return None
        fp, ws = self._fp(tc), self.workspace_hash()
        same = [r for (f, r, w) in self.history if f == fp and w == ws]
        if len(same) >= self.repeats - 1 and len(set(same)) == 1:
            if fp in self.warned:
                self.caught.append({"tool": tc["name"], "stage": "escalated"})
                answer = interrupt({"type": "loop", "tool": tc["name"], "args": tc.get("args"),
                                    "message": "The builder keeps repeating the same call with the same result and no change to the code."})
                if not (isinstance(answer, dict) and answer.get("allow")):
                    return ToolMessage(content="Stopped by the user: this call was looping. Change strategy: re-read the failing evidence and re-plan.",
                                       tool_call_id=tc["id"], name=tc["name"], status="error")
                self.warned.discard(fp)
                return None
            self.warned.add(fp)
            self.caught.append({"tool": tc["name"], "stage": "warned"})
            return ToolMessage(
                content=(f"Skipped: this is the {self.repeats}rd identical `{tc['name']}` call with the same result and no change to the "
                         "code or ledger in between. You're looping. Change strategy: re-read the failing evidence, form a new "
                         "hypothesis, and change something before trying again."),
                tool_call_id=tc["id"], name=tc["name"], status="error")
        return None

    def _after(self, request, result) -> Any:
        tc = request.tool_call
        if tc["name"] in self.exempt:
            return result
        content = _content(result)
        self.history.append((self._fp(tc), hashlib.sha256(content.encode()).hexdigest()[:16], self.workspace_hash()))
        if tc["name"] in ("write_file", "edit_file") and isinstance(result, ToolMessage) and result.status != "error":
            path = str((tc.get("args") or {}).get("file_path", ""))
            progress = self.progress()
            if self._progress_at_edit.get(path) != progress:
                self.edits[path] = 0
                self._progress_at_edit[path] = progress
            self.edits[path] += 1
            n = self.edits[path]
            if n == self.churn_nudge:
                self.caught.append({"tool": "edit_churn", "path": path, "stage": "nudged"})
                result.content = f"{content}\n\nNote: {path} has been edited {n} times with no progress at the gate. Step back: re-read the failing check's evidence before editing it again."
            elif n >= 2 * self.churn_nudge:
                self.caught.append({"tool": "edit_churn", "path": path, "stage": "escalated"})
                interrupt({"type": "edit_churn", "path": path, "edits": n,
                           "message": f"{path} has been edited {n} times without the checks improving."})
        return result

    async def awrap_tool_call(self, request, handler):
        if (skip := await asyncio.to_thread(self._before, request)) is not None:
            return skip
        result = await handler(request)
        return await asyncio.to_thread(self._after, request, result)

    def wrap_tool_call(self, request, handler):
        if (skip := self._before(request)) is not None:
            return skip
        return self._after(request, handler(request))


# ------------------------------------------------------------------ post-edit feedback

class PostEditCheck(AgentMiddleware):
    """After a successful edit of a TS/TSX file: format it, typecheck the project
    incrementally, and attach the errors for that file to the tool result (A#15).
    Concurrent edits share one typecheck run (coalesced by generation)."""

    TYPECHECK = ("pnpm exec next typegen >/dev/null 2>&1; "
                 "pnpm exec tsc --noEmit --incremental --tsBuildInfoFile .next/cache/tsc.tsbuildinfo --pretty false")

    def __init__(self, sandbox: DockerSandbox, *, enabled: bool = True) -> None:
        super().__init__()
        self.sandbox, self.enabled = sandbox, enabled
        self._lock = asyncio.Lock()
        self._gen = 0
        self._checked_gen = -1
        self._last: str = ""

    @property
    def name(self) -> str:
        return "PostEditCheck"

    async def _typecheck(self) -> str:
        self._gen += 1
        my_gen = self._gen
        async with self._lock:
            if self._checked_gen < my_gen:
                gen_at_start = self._gen
                res = await asyncio.to_thread(self.sandbox.run, self.TYPECHECK, timeout=180)
                self._last, self._checked_gen = res.output, gen_at_start
            return self._last

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        tc = request.tool_call
        if not self.enabled or tc["name"] not in ("write_file", "edit_file") or not isinstance(result, ToolMessage) or result.status == "error":
            return result
        path = str((tc.get("args") or {}).get("file_path", ""))
        if not path.endswith((".ts", ".tsx")):
            return result
        rel = path.lstrip("/")
        await asyncio.to_thread(self.sandbox.run, f"pnpm exec prettier --log-level error --write {rel!r}", timeout=60)
        self.sandbox._read_hashes[path] = self.sandbox._hash(path) or ""  # formatting isn't a foreign change
        out = await self._typecheck()
        mine = [l for l in out.splitlines() if l.startswith(rel + ":")]
        total = next((l for l in out.splitlines() if "type error" in l), "")
        if not total and "[exit 0]" in out:
            note = "typecheck: clean"
        elif mine:
            note = f"typecheck: {len(mine)} error(s) in this file:\n" + "\n".join(mine[:10]) + (f"\n({total.split('·')[-1].strip()} in the project)" if total else "")
        else:
            note = f"typecheck: no errors in this file ({total.split('·')[-1].strip() if total else 'see log'} elsewhere)"
        result.content = f"{_content(result)}\n{note}"
        return result
