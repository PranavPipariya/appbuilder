"""The builder's sandbox: files on the host-side bind mount of app/, commands inside the
project's `web` container (brief §4.4, addendum A#6, A#9, A#15).

- Commands go through a policy. Refused: long-lived processes (the supervisor owns them, A#18),
  git writes, writes or cd outside /app, broad rm. Everything else runs: the container is the
  sandbox (it holds no harness secrets; the OpenRouter key never reaches it), so asking the user
  mid-build buys nothing. `Settings.ask_before_commands` brings back the approval prompt.
- Every command has a timeout; on timeout the whole process group inside the container
  is killed (Phase 0 finding F5) and a structured result is returned.
- Output is shaped at the source: errors extracted and deduplicated, the full log saved
  under /runs/<run>/exec/ for reading on demand (A#9).
- Edits are rejected if the agent hasn't read the file, or it changed since the read
  (stale-read protection); ambiguous replacements report where the matches are (A#15).
"""

from __future__ import annotations

import hashlib
import re
import shlex
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from deepagents.backends import FilesystemBackend, StateBackend
from deepagents.backends.filesystem import _raise_if_symlink_loop
from deepagents.backends.protocol import EditResult, ExecuteResponse, SandboxBackendProtocol, WriteResult
from langgraph.types import interrupt

from .config import clean_env
from .redact import REDACTOR

# ---------------------------------------------------------------- command policy

READ_ONLY = {"sleep", "wait", "ps", "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "pwd", "echo", "true", "test", "stat", "file", "tree", "du", "diff", "sort", "uniq", "jq", "which"}
LONG_LIVED = re.compile(r"\b(next\s+(dev|start)|pnpm\s+(run\s+)?(dev|start)|npm\s+(run\s+)?(dev|start)|nodemon|tail\s+-f|sleep\s+\d{3,}|watch\b)")
TEST_TOOLING = re.compile(r"^\s*(sudo\s+)?(apt-get|apt|apk)\s|[;&|]\s*(apt-get|apt|apk)\s|\bplaywright\s+(install|test)\b|"
                          r"\b(add|install|i)\b[^;&|]*(@playwright/test|vitest|jest|cypress|puppeteer)")  # F60
GIT_READ = {"status", "diff", "log", "show", "ls-files", "blame", "rev-parse"}
PNPM_INSTALL = {"install", "i", "add", "remove", "rm", "uninstall", "update", "up"}
PNPM_SCRIPTS_BUILD = {"build", "typecheck", "lint"}
PNPM_SCRIPTS_MIGRATE = {"db:generate", "db:migrate", "auth:schema"}
NPX_OK = {"tsc", "eslint", "prettier", "drizzle-kit", "next", "auth"}
_SAFE_REDIR = re.compile(r"(?:^|\s)(?:[0-9]*>&[0-9]+|&?>\s*/dev/null|[0-9]*>\s*/dev/null)(?=\s|$|[|;&])")


@dataclass(frozen=True)
class Verdict:
    decision: str          # "allow" | "deny" | "approve"
    cls: str = "read"      # lock class: read | install | build | migrate | test | write
    reason: str = ""


def _segments(command: str) -> list[str]:
    cleaned = _SAFE_REDIR.sub(" ", command)
    parts = re.split(r"\|\||&&|;|\||&", cleaned)
    return [p.strip() for p in parts if p.strip()]


def classify(command: str) -> Verdict:
    """Decide whether a builder command runs, is refused, or needs the user's approval."""
    if LONG_LIVED.search(command):
        return Verdict("deny", reason="Long-lived processes are owned by the harness. The dev server is already running; "
                                     "use services_restart('web') or services_logs('web') instead.")
    if TEST_TOOLING.search(command):
        return Verdict("deny", reason=("Checks are written and run by the verifier's tester in a clean test environment; "
                                       "don't install test tools, system packages or write test suites. Fix the app code "
                                       "that a failing check points to, then hand back."))
    if re.search(r"\$\(|`", command):
        return Verdict("approve", reason="command substitution")
    if re.search(r"(^|\s)>{1,2}\s*/(?!app/|tmp/|dev/null)", command):
        return Verdict("deny", reason="Writing outside /app is not allowed.")
    classes: list[str] = []
    for seg in _segments(command):
        try:
            argv = shlex.split(seg)
        except ValueError:
            return Verdict("approve", reason="unparseable command")
        while argv and re.fullmatch(r"[A-Z_][A-Z0-9_]*=\S*", argv[0]):
            argv = argv[1:]  # leading VAR=value assignments
        if not argv:
            continue
        head, rest = argv[0], argv[1:]
        if head in READ_ONLY or (head == "sed" and "-n" in rest and "-i" not in rest):
            classes.append("read")
        elif head == "cd":
            target = rest[0] if rest else "/app"
            if target == "/app" or target.startswith("/app/") or (not target.startswith(("/", "..")) and ".." not in Path(target).parts):
                classes.append("read")
            else:
                return Verdict("deny", reason="Changing directory outside /app is not allowed.")
        elif head == "git":
            if rest and rest[0] in GIT_READ:
                classes.append("read")
            else:
                return Verdict("deny", reason="The harness commits once per turn; git writes are not allowed. "
                                             "git status/diff/log/show are fine.")
        elif head == "pnpm":
            sub = rest[0] if rest else ""
            script = rest[1] if sub == "run" and len(rest) > 1 else sub
            if sub in PNPM_INSTALL:
                classes.append("install")
            elif script in PNPM_SCRIPTS_BUILD:
                classes.append("build")
            elif script in PNPM_SCRIPTS_MIGRATE:
                classes.append("migrate")
            elif sub in ("exec",) and len(rest) > 1 and rest[1] in NPX_OK:
                classes.append("migrate" if rest[1] == "drizzle-kit" else "build")
            elif sub in NPX_OK:
                classes.append("migrate" if sub == "drizzle-kit" else "build")
            elif sub in ("dlx",):
                return Verdict("approve", reason="pnpm dlx downloads and runs a package")
            else:
                return Verdict("approve", reason=f"pnpm {sub} isn't on the allow-list")
        elif head in ("npx", "pnpx") and rest and rest[0] in NPX_OK:
            classes.append("migrate" if rest[0] == "drizzle-kit" else "build")
        elif head in ("tsc", "eslint", "prettier"):
            classes.append("build")
        elif head == "node" and rest[:1] == ["-e"]:
            classes.append("read")
        elif head in ("mkdir", "touch", "cp", "mv"):
            if any(a.startswith(("/", "..")) and not a.startswith("/app/") for a in rest if not a.startswith("-")):
                return Verdict("deny", reason="Paths outside /app are not allowed.")
            classes.append("write")
        elif head == "rm":
            targets = [a for a in rest if not a.startswith("-")]
            if not targets or any(t in (".", "/", "*", "/app", "/app/") or t.startswith(("/", "..")) and not t.startswith("/app/") for t in targets):
                return Verdict("deny", reason="That rm target is too broad or outside /app; delete specific files.")
            classes.append("write")
        elif head in ("curl", "wget"):
            return Verdict("approve", reason="network fetch")
        else:
            return Verdict("approve", reason=f"`{head}` isn't on the allow-list")
    order = ["install", "migrate", "build", "write", "test", "read"]
    return Verdict("allow", cls=next((c for c in order if c in classes), "read"))


# ---------------------------------------------------------------- output shaping

_TS_ERR = re.compile(r"^(?P<file>[^\s(][^(]*)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<msg>.*)$")
_ESLINT_FILE = re.compile(r"^(/app/)?\S+\.(t|j)sx?$")
_ESLINT_ERR = re.compile(r"^\s+(\d+):(\d+)\s+(error|warning)\s+(.*)$")
_GENERIC_ERR = re.compile(r"(?i)(error|failed|cannot find|not found|unexpected|exception|denied|ERR_|✗|⨯)")


def shape(output: str, exit_code: int, log_ref: str, limit: int = 4000) -> str:
    """Errors first, deduplicated and capped; the full log stays on disk."""
    lines = output.splitlines()
    ts = [m for m in (_TS_ERR.match(l.strip()) for l in lines) if m]
    if ts:
        seen, out = set(), []
        for m in ts:
            key = (m["file"], m["line"], m["code"])
            if key not in seen:
                seen.add(key)
                out.append(f"{m['file']}:{m['line']}:{m['col']} {m['code']} {m['msg']}")
        body = "\n".join(out[:30]) + (f"\n… {len(out) - 30} more type errors" if len(out) > 30 else "")
        return f"exit {exit_code} · {len(out)} type error(s)\n{body}\n[full log: {log_ref}]"
    eslint, current = [], None
    for l in lines:
        if _ESLINT_FILE.match(l.strip()):
            current = l.strip()
        elif current and (m := _ESLINT_ERR.match(l)) and m[3] == "error":
            eslint.append(f"{current}:{m[1]}:{m[2]} {m[4].strip()}")
    if eslint:
        body = "\n".join(dict.fromkeys(eslint[:30]))
        return f"exit {exit_code} · {len(eslint)} lint error(s)\n{body}\n[full log: {log_ref}]"
    if len(output) <= limit:
        return f"{output.rstrip()}\n[exit {exit_code}]"
    errs = list(dict.fromkeys(l for l in lines if _GENERIC_ERR.search(l)))[:25]
    head, tail = lines[:15], lines[-40:]
    parts = [f"exit {exit_code} · {len(lines)} lines (shaped)"]
    if errs:
        parts += ["-- error-like lines --", *errs]
    parts += ["-- head --", *head, "-- tail --", *tail, f"[full log: {log_ref}]"]
    return "\n".join(parts)


# ---------------------------------------------------------------- backend

def ask_user(command: str, reason: str) -> bool:
    """Pause the graph and ask the user (only when Settings.ask_before_commands is on)."""
    return bool(interrupt({"type": "command_approval", "command": command, "reason": reason}))


class DockerSandbox(FilesystemBackend, SandboxBackendProtocol):
    """Files via app/ on the host; commands via `docker exec` in the web container."""

    def __init__(self, app_dir: Path, container: str, logs_dir: Path | Callable[[], Path], *, default_timeout: int = 300,
                 approve=None) -> None:
        super().__init__(root_dir=app_dir, virtual_mode=True)
        self.app_dir = app_dir
        self.container = container
        self._logs_dir = logs_dir
        self.default_timeout = default_timeout
        # None = run everything the policy doesn't refuse (the default); a callable asks first.
        self._approve = approve
        self._read_hashes: dict[str, str] = {}
        self._lock = threading.Lock()
        self._seq = 0

    def _resolve_path(self, key: str) -> Path:
        """deepagents rejects any path *containing* "..", which blocks every Next.js catch-all route
        (`[...all]`, `[...slug]`, `[[...slug]]`): the builder could never write or edit one (F48). Refuse
        only a real `..` segment; the check that the result stays inside the app folder is unchanged."""
        vpath = key if key.startswith("/") else "/" + key
        if ".." in PurePosixPath(vpath).parts or vpath.startswith("~"):
            raise ValueError("Path traversal not allowed")
        full = (self.cwd / vpath.lstrip("/")).resolve()
        try:
            full.relative_to(self.cwd)
        except ValueError:
            raise ValueError(f"Path:{full} outside root directory: {self.cwd}") from None
        _raise_if_symlink_loop(full)
        return full

    @property
    def logs_dir(self) -> Path:
        return self._logs_dir() if callable(self._logs_dir) else self._logs_dir

    @property
    def id(self) -> str:
        return self.container

    # -- stale-read protection
    def _hash(self, file_path: str) -> str | None:
        p = self.app_dir / file_path.lstrip("/")
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None

    def read(self, file_path: str, *args, **kwargs):
        result = super().read(file_path, *args, **kwargs)
        if (h := self._hash(file_path)) is not None:
            self._read_hashes[file_path] = h
        return result

    def _stale(self, file_path: str) -> str | None:
        current = self._hash(file_path)
        if current is None:
            return None  # new file
        seen = self._read_hashes.get(file_path)
        if seen is None:
            return f"Error: read {file_path} before changing it (it exists and you haven't read it this session)."
        if seen != current:
            return f"Error: {file_path} changed since you last read it. Read it again, then make your edit."
        return None

    def write(self, file_path: str, content: str) -> WriteResult:
        if err := self._stale(file_path):
            return WriteResult(error=err, path=None)
        if self._hash(file_path) is None:
            # New files are created inside the container: when a new folder and file are
            # created from the host within milliseconds, the dev server's watcher misses the
            # file and the route stays 404 until a restart (measured in Phase 3).
            result = self._write_in_container(file_path, content)
        else:
            result = super().write(file_path, content)
        if not result.error and (h := self._hash(file_path)):
            self._read_hashes[file_path] = h
        return result

    def _write_in_container(self, file_path: str, content: str) -> WriteResult:
        rel = file_path.lstrip("/")
        if ".." in Path(rel).parts:
            return WriteResult(error="Error: path escapes /app.", path=None)
        target = f"/app/{rel}"
        p = subprocess.run(["docker", "exec", "-i", self.container, "sh", "-c",
                            f"mkdir -p {shlex.quote(str(Path(target).parent))} && cat > {shlex.quote(target)}"],
                           input=content, capture_output=True, text=True, env=clean_env(), timeout=30)
        if p.returncode != 0:
            return super().write(file_path, content)  # fall back to the host path
        return WriteResult(error=None, path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        if err := self._stale(file_path):
            return EditResult(error=err, path=None, occurrences=None)
        result = super().edit(file_path, old_string, new_string, replace_all=replace_all)
        if result.error and "appears" in result.error:
            text = (self.app_dir / file_path.lstrip("/")).read_text(errors="replace")
            first = old_string.splitlines()[0] if old_string else ""
            locs = [str(i + 1) for i, l in enumerate(text.splitlines()) if first and first in l][:10]
            result = EditResult(error=f"{result.error} Matches start at lines {', '.join(locs)}.", path=None, occurrences=None)
        if not result.error and (h := self._hash(file_path)):
            self._read_hashes[file_path] = h
        return result

    # -- execute
    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        verdict = classify(command)
        if verdict.decision == "deny":
            return ExecuteResponse(output=f"Refused: {verdict.reason}", exit_code=126, truncated=False)
        if verdict.decision == "approve" and self._approve is not None and not self._approve(command, verdict.reason):
            return ExecuteResponse(output=f"Not run: the user declined `{command}` ({verdict.reason}). Find another way.",
                                   exit_code=126, truncated=False)
        return self.run(command, timeout=timeout)

    def run(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        timeout = timeout or self.default_timeout
        with self._lock:
            self._seq += 1
            seq = self._seq
        tag = uuid.uuid4().hex[:8]
        pidfile = f"/tmp/exec-{tag}.pid"
        inner = f"echo $$ > {pidfile}; exec bash -lc {shlex.quote(command)}"
        argv = ["docker", "exec", "-w", "/app", self.container, "setsid", "-w", "bash", "-c", inner]
        logs_dir = self.logs_dir
        logs_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", command.lower())[:40].strip("-")
        log_path = logs_dir / f"{seq:03d}-{slug}.log"
        log_ref = f"/runs/{logs_dir.parent.name}/exec/{log_path.name}"
        kill_group = ["docker", "exec", self.container, "bash", "-c", f"kill -KILL -- -$(cat {pidfile}) 2>/dev/null; rm -f {pidfile}"]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=clean_env())
            raw, code, timed_out = p.stdout + p.stderr, p.returncode, False
            # Commands never leave processes behind (e.g. `node server.js &`): the supervisor owns long-lived ones.
            subprocess.run(kill_group, capture_output=True, env=clean_env())
        except subprocess.TimeoutExpired as e:
            subprocess.run(kill_group, capture_output=True, env=clean_env())
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            raw, code, timed_out = out + err, 124, True
        raw = REDACTOR.text(raw)
        log_path.write_text(f"$ {command}\n{raw}")
        if timed_out:
            tail = "\n".join(raw.splitlines()[-40:])
            return ExecuteResponse(output=f"Timed out after {timeout}s; the whole process tree was killed.\nlast lines:\n{tail}\n[full log: {log_ref}]",
                                   exit_code=124, truncated=True)
        shaped = shape(raw, code, log_ref)
        return ExecuteResponse(output=shaped, exit_code=code, truncated=len(shaped) < len(raw))


class SandboxStateBackend(StateBackend, SandboxBackendProtocol):
    """Default backend for a CompositeBackend that routes /app/ to DockerSandbox.

    Keeps deepagents' internal scratch files (/large_tool_results, /conversation_history)
    in checkpoint state instead of polluting /app/, while delegating `execute` to the
    project's DockerSandbox so FilesystemMiddleware exposes the `execute` tool.
    """

    def __init__(self, sandbox: DockerSandbox) -> None:
        super().__init__()
        self._sandbox = sandbox

    @property
    def id(self) -> str:
        return self._sandbox.id

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return self._sandbox.execute(command, timeout=timeout)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return await self._sandbox.aexecute(command, timeout=timeout)
