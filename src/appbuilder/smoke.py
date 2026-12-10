"""`appbuilder smoke`: the whole loop end to end on a tiny app, every model on the cheapest one (F96).

It drives the real terminal UI the way a user would (Enter for recommended answers, `approve`, `y` to
deploy prompts), against the real Docker stack, and reports time, cost and where it ended. It tests the
wiring (planning → slices → checks → final pass → deploy), not build quality: expect a few cents and a few
minutes. Use it after harness changes, before spending on a real run.

    uv run appbuilder smoke             # build + verify
    uv run appbuilder smoke --deploy    # ... then /deploy through Neon + Vercel
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

from .config import PROJECTS_ROOT

IDEA = "a private notes list: I sign up, add notes with a title, see them newest first, and delete them. Only I can see my notes."
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")


def run(deploy: bool = False, timeout_min: int = 30, keep: bool = False) -> int:
    try:
        import pexpect
    except ImportError:
        print("appbuilder smoke needs the dev dependencies: uv sync --group dev")
        return 2
    name = f"smoke-{time.strftime('%m%d-%H%M%S')}"
    log_path = PROJECTS_ROOT / f"{name}.smoke.log"
    PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "w")
    env = {**os.environ, "APPBUILDER_CHEAP": "1", "TERM": "xterm-256color"}
    t0 = time.time()
    c = pexpect.spawn(sys.executable, ["-m", "appbuilder.cli", "new", name], encoding="utf-8",
                      timeout=timeout_min * 60, dimensions=(50, 180), env=env)
    c.logfile_read = log
    pats = [r"What do you want to build", r"Enter for the recommended", r"approve, or change something",
            r"How do you want to work", r"\[y/N\]", r"k to keep trying|a to accept it as built",
            r"Your app is ready|Not done yet", r"Live at https?://\S+|deploy · \w+|deploy failed:[^\n]+",
            r"Type a new cap in dollars", r"Where should it go live|Custom domain\?"]
    result, deployed, link = "timeout", False, ""
    deadline = time.time() + timeout_min * 60
    while time.time() < deadline:
        try:
            i = c.expect(pats, timeout=max(10, deadline - time.time()))
        except (pexpect.TIMEOUT, pexpect.EOF) as e:
            result = type(e).__name__.lower()
            break
        if i == 0:
            time.sleep(1); c.sendline(IDEA)
        elif i == 1:
            c.sendline("")
        elif i == 2:
            c.sendline("approve")
        elif i == 3:
            c.sendline("1")
        elif i == 4:
            c.sendline("y")
        elif i == 5:
            c.sendline("d" if "keep trying" in (c.after or "") else "a")
        elif i == 6:
            if deployed:
                continue                       # the finish card can repeat; the deploy result is what we wait for
            result = "ready" if "ready" in (c.after or "") else "open items"
            if deploy:
                deployed = True
                try:
                    c.expect(r"›", timeout=120)   # wait until the turn is over and the prompt is back
                except Exception:
                    pass
                time.sleep(3); c.sendline("/deploy")
                continue
            break
        elif i == 7:
            m = re.search(r"https?://\S+", c.after or "")
            link = m.group(0) if m else (c.after or "")
            break
        elif i == 8:
            c.sendline("")
            result = "budget cap"
            break
        elif i == 9:
            c.sendline("")          # Enter: vercel, no custom domain
    elapsed = time.time() - t0
    c.sendline("/quit"); time.sleep(2); c.close(force=True); log.close()
    cost = 0.0
    cost_file = PROJECTS_ROOT / name / ".harness" / "cost.jsonl"
    if cost_file.exists():
        cost = sum(json.loads(l).get("usd") or 0 for l in cost_file.read_text().splitlines() if l.strip())
    print(f"smoke {name}: {result} in {elapsed / 60:.1f} min · ${cost:.3f}" + (f" · {link}" if link else ""))
    print(f"full screen log: {log_path}")
    if not keep:
        cleanup(name)
    return 0 if result in ("ready", "open items") else 1


def cleanup(name: str) -> None:
    """A smoke project is throwaway: remove its containers, volumes and folder (F102: five smoke runs filled
    Docker's disk and the sixth couldn't start). The screen log is kept."""
    import shutil
    from .stack import Stack
    from .workspace import Project
    proj = PROJECTS_ROOT / name
    try:
        project = Project.open(name)
        Stack(project).down(volumes=True)
    except Exception as e:  # never leave the user with a half-deleted project and no word about it
        print(f"couldn't remove the smoke project's containers ({type(e).__name__}); remove {proj} by hand")
        return
    _cleanup_cloud(project)
    shutil.rmtree(proj, ignore_errors=True)


def _cleanup_cloud(project) -> None:
    """A --deploy smoke run leaves a Vercel project and a Neon branch named after it: remove both (only ever
    smoke-* projects, which exist for this test alone)."""
    import subprocess
    from .config import clean_env
    from .deploy.targets import Neon, deploy_secrets
    if not project.slug.startswith("smoke-") or not (project.harness / "deploy").exists():
        return
    subprocess.run(["vercel", "project", "rm", project.slug, "--confirm-name", project.slug], capture_output=True,
                   text=True, env=clean_env(), timeout=120)
    try:
        s = deploy_secrets()
        if s.get("NEON_API_KEY") and s.get("NEON_PROJECT_ID"):
            n = Neon(s["NEON_API_KEY"])
            b = n.find_branch(s["NEON_PROJECT_ID"], f"app-{project.slug}")
            if b:
                n.delete_branch(s["NEON_PROJECT_ID"], b["id"])
    except Exception as e:
        print(f"couldn't remove the smoke app's database branch app-{project.slug} ({type(e).__name__}); delete it in Neon")
