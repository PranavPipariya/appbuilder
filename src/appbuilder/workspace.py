"""Project workspaces: ~/appbuilder-projects/<slug>/{app/, .harness/, compose.yaml}.

app/ is its own git repo (one commit per turn → /undo). .harness/ holds everything the
harness owns; it is never mounted into a container.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import socket
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import PROJECTS_ROOT, TEMPLATE_DIR, clean_env, write_json
from .redact import REDACTOR

HARNESS_SUBDIRS = ("intent", "acceptance", "hidden", "runs", "decisions", "evidence")
_GIT_ID = ["-c", "user.name=appbuilder", "-c", "user.email=appbuilder@localhost"]


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "app")[:40]


def _free_port(start: int = 3000) -> int:
    for port in range(start, start + 200):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("no free port in 3000-3199")


@dataclass
class Project:
    root: Path

    @property
    def slug(self) -> str:
        return self.root.name

    @property
    def app(self) -> Path:
        return self.root / "app"

    @property
    def harness(self) -> Path:
        return self.root / ".harness"

    @property
    def meta(self) -> dict:
        return json.loads((self.harness / "project.json").read_text())

    def update_meta(self, **changes) -> None:
        write_json(self.harness / "project.json", {**self.meta, **changes})

    @property
    def checkpoint_db(self) -> Path:
        return self.harness / "checkpoints.sqlite"

    def secrets(self) -> dict[str, str]:
        out = {}
        for line in (self.harness / "secrets.env").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k] = v
                REDACTOR.add(k, v)
        return out

    # ---- git (app/ is its own repo)
    def git(self, *args: str, check: bool = True, strip: bool = True) -> str:
        p = subprocess.run(["git", "-C", str(self.app), *_GIT_ID, *args], capture_output=True, text=True, env=clean_env())
        if check and p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
        return p.stdout.strip() if strip else p.stdout

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def dirty_files(self) -> list[str]:
        # porcelain lines are "XY path"; don't strip, the first column can be a space
        return [line[3:] for line in self.git("status", "--porcelain", strip=False).splitlines() if line.strip()]

    def commit_turn(self, message: str) -> str | None:
        """Commit everything the turn changed. Returns the new sha, or None if nothing changed."""
        if not self.dirty_files():
            return None
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.head()

    # ---- lifecycle
    @classmethod
    def create(cls, name: str, root: Path | None = None) -> "Project":
        base = root or PROJECTS_ROOT
        slug, n = slugify(name), 1
        while (base / slug).exists():
            n += 1
            slug = f"{slugify(name)}-{n}"
        proj = cls(base / slug)
        proj.harness.mkdir(parents=True)
        for d in HARNESS_SUBDIRS:
            (proj.harness / d).mkdir()
        shutil.copytree(TEMPLATE_DIR / "app", proj.app, ignore=shutil.ignore_patterns("node_modules", ".next", "*.tsbuildinfo"))
        shutil.copy(TEMPLATE_DIR / "compose.yaml", proj.root / "compose.yaml")
        secrets_file = proj.harness / "secrets.env"
        secrets_file.write_text(f"BETTER_AUTH_SECRET={secrets.token_hex(32)}\n")
        secrets_file.chmod(0o600)
        write_json(proj.harness / "project.json", {
            "name": name,
            "slug": slug,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "port": _free_port(),
            "turn": 0,
        })
        proj.git("init", "-q", "-b", "main")
        proj.git("add", "-A")
        proj.git("commit", "-q", "-m", "template")
        return proj

    @classmethod
    def open(cls, slug: str, root: Path | None = None) -> "Project":
        proj = cls((root or PROJECTS_ROOT) / slug)
        if not (proj.harness / "project.json").exists():
            raise FileNotFoundError(f"no project named {slug!r} in {root or PROJECTS_ROOT}")
        return proj

    @staticmethod
    def list(root: Path | None = None) -> list["Project"]:
        base = root or PROJECTS_ROOT
        if not base.exists():
            return []
        projs = [Project(p) for p in base.iterdir() if (p / ".harness" / "project.json").exists()]
        return sorted(projs, key=lambda p: (p.harness / "project.json").stat().st_mtime, reverse=True)
