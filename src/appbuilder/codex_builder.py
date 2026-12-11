"""Codex CLI builder backend: runs `codex exec` against the project's `/app` directory.

Used when `settings.builder_backend == "codex"`. The deepagents orchestrator, intent planner,
and blind Playwright spec-tester stay on OpenRouter (~$0.50–$0.90/app), while the heavy
code-writing slices run via the user's official Codex CLI (`$0` API spend).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from .builder import BUILDER_PROMPT
from .config import Settings
from .ledger import Ledger
from .trace import Tracer
from .workspace import Project


def find_codex() -> str:
    found = shutil.which("codex")
    if found:
        return found
    for cand in sorted(Path.home().glob(".nvm/versions/node/*/bin/codex"), reverse=True):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    raise FileNotFoundError("`codex` CLI not found on PATH. Install it with: npm install -g @openai/codex")


def build_codex_prompt(project: Project, ledger: Ledger, brief: str) -> str:
    compose = project.root / "compose.yaml"
    mem_path = project.harness / "memory" / "AGENTS.md"
    memory = mem_path.read_text() if mem_path.exists() else ""
    env_note = (
        f"## Host Execution Environment\n"
        f"- Your working directory is `{project.app}` (bind-mounted as `/app` inside the running Docker `web` container).\n"
        f"- Edit files directly in this directory using normal relative paths (e.g. `src/db/schema.ts`, `src/app/page.tsx`).\n"
        f"- Do NOT read or modify anything outside `{project.app}` (never touch `../.harness`).\n"
        f"- To run database migrations, typecheck, or lint inside the live Docker container, use:\n"
        f"  - `docker compose -f {compose} exec -T web pnpm db:generate`\n"
        f"  - `docker compose -f {compose} exec -T web pnpm db:migrate`\n"
        f"  - `docker compose -f {compose} exec -T web pnpm typecheck`\n"
        f"  - `docker compose -f {compose} exec -T web pnpm lint`\n"
        f"  - `docker compose -f {compose} exec -T web pnpm build` (only when asked in the final pass)\n"
        f"- The dev server is already running inside `web` and hot-reloads on file edits.\n"
    )
    parts = [
        BUILDER_PROMPT,
        env_note,
        f"## Project Memory\n{memory}" if memory.strip() else "",
        f"## Current Approved Intent Ledger\n{ledger.render(include_rejected=False)}",
        f"## Task\n{brief}",
    ]
    return "\n\n".join(p for p in parts if p)


async def run_codex_builder(
    project: Project,
    ledger: Ledger,
    brief: str,
    *,
    settings: Settings,
    tracer: Tracer,
    on_event: Callable[[str, str], None] | None = None,
    timeout_s: int = 900,
) -> str:
    codex = find_codex()
    prompt = build_codex_prompt(project, ledger, brief)
    cmd = [
        codex, "exec",
        "-m", settings.codex_model,
        "-c", 'model_reasoning_effort="low"',
        "-c", 'approval_policy="never"',
        "--ignore-user-config",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--ephemeral",
        "--json",
        "-C", str(project.app),
        "-",
    ]
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(project.app),
    )
    assert proc.stdin and proc.stdout and proc.stderr
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()

    last_msg = ""
    usage: dict = {}
    stderr_lines: list[str] = []

    async def read_stderr():
        assert proc.stderr
        async for raw in proc.stderr:
            stderr_lines.append(raw.decode(errors="replace").rstrip())

    stderr_task = asyncio.create_task(read_stderr())
    try:
        async def read_stdout():
            nonlocal last_msg, usage
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type", "")
                if etype == "item.completed":
                    item = ev.get("item") or {}
                    itype = item.get("type", "")
                    if itype == "agent_message":
                        txt = (item.get("text") or "").strip()
                        if txt:
                            last_msg = txt
                            if on_event:
                                on_event("message", txt)
                    elif itype == "command_execution":
                        c = (item.get("command") or "").strip()
                        if on_event and c:
                            on_event("cmd", c)
                    elif itype == "file_change":
                        changes = item.get("changes") or []
                        paths = [Path(ch.get("path", "")).name for ch in changes if ch.get("path")]
                        if on_event and paths:
                            on_event("files", ", ".join(paths[:4]) + (f" +{len(paths) - 4} more" if len(paths) > 4 else ""))
                elif etype == "turn.completed":
                    usage = ev.get("usage") or {}

        await asyncio.wait_for(read_stdout(), timeout=timeout_s)
        await asyncio.wait_for(proc.wait(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        last_msg = last_msg or f"codex builder timed out after {timeout_s}s"
    finally:
        stderr_task.cancel()
        try:
            await stderr_task
        except asyncio.CancelledError:
            pass

    ms = int((time.monotonic() - t0) * 1000)
    tracer.write({
        "type": "model_call",
        "role": "builder",
        "model": f"codex/{settings.codex_model}",
        "latency_ms": ms,
        "in": int(usage.get("input_tokens") or 0),
        "cached": int(usage.get("cached_input_tokens") or 0),
        "out": int(usage.get("output_tokens") or 0),
        "usd": 0.0,
        "rc": proc.returncode,
    })
    if proc.returncode and not last_msg:
        err = "\n".join(stderr_lines[-5:])
        raise RuntimeError(f"codex exec failed (rc={proc.returncode}): {err}")
    return last_msg
