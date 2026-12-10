"""A clean test environment per verification run: the rung between the builder's sandbox and a preview.

The builder works against the dev server and a database it has been poking at. Checks run there
prove "it worked in a messy dev environment". This module stands up, beside the dev stack:

- a snapshot of the app's working tree (tracked + untracked, not ignored), so the builder can keep
  editing without changing what is under test;
- a brand-new database migrated from zero, with the read-only verifier role granted on it;
- a production build of the snapshot (`pnpm build`), served with `pnpm start` on the stack's
  network under the alias `checkweb` (single label, not a preloaded HSTS TLD: F9).

The runner reaches it at http://checkweb:3000 with DB_RO_URL pointing at the fresh database.
Torn down at the end of every run; nothing in it survives.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .config import clean_env
from .redact import REDACTOR
from .sandbox import shape
from .stack import Stack, _run

ALIAS = "checkweb"
BASE_URL = f"http://{ALIAS}:3000"


@dataclass
class EnvResult:
    ok: bool
    summary: str
    log_path: str | None = None
    seconds: float = 0.0


@dataclass
class TestEnv:
    __test__ = False
    stack: Stack
    db_name: str = field(default_factory=lambda: f"check_{uuid.uuid4().hex[:8]}")
    started: bool = False

    @property
    def container(self) -> str:
        return f"{self.stack.name}-{ALIAS}"

    @property
    def snapshot_dir(self) -> Path:
        return self.stack.project.root / ".checkenv" / "src"

    @property
    def ro_url(self) -> str:
        return f"postgres://verifier_ro:verifier_ro@db:5432/{self.db_name}"

    def runner_env(self) -> dict[str, str]:
        """Env for `docker exec` into the runner so checks hit this environment, not the dev server."""
        return {"APP_URL": BASE_URL, "DB_RO_URL": self.ro_url}

    # ---------------------------------------------------------------- lifecycle
    def up(self, log_file: Path, log_ref: str, *, timeout: int = 420) -> EnvResult:
        t0 = time.monotonic()
        self.cleanup_stale()
        web = self._inspect(self.stack.container("web"))
        if web is None:
            return EnvResult(False, "web container missing; cannot build the test environment", log_ref)
        nm = next((m for m in web.get("Mounts") or [] if m.get("Destination") == "/app/node_modules"), None)
        networks = list((web.get("NetworkSettings", {}).get("Networks") or {}).keys())
        if not nm or not nm.get("Name") or not networks:
            return EnvResult(False, "dev stack is missing node_modules volume or network", log_ref)

        self._snapshot()
        db_log = self._create_db()
        argv = ["docker", "run", "-d", "--name", self.container, "--network", networks[0], "--network-alias", ALIAS,
                "--memory", "1200m", "--cpus", "4", "--pids-limit", "512",
                "-v", f"{self.snapshot_dir.resolve()}:/app", "-v", f"{nm['Name']}:/app/node_modules:ro", "-v", "/app/.next",
                "-w", "/app"]
        for k, v in self._env(web).items():
            argv += ["-e", f"{k}={v}"]
        argv += [web["Config"]["Image"], "sh", "-c", "pnpm db:migrate && pnpm build && exec pnpm start -p 3000 -H 0.0.0.0"]
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=clean_env())
        if p.returncode != 0:
            log_file.write_text(REDACTOR.text(db_log + p.stdout + p.stderr))
            return EnvResult(False, "could not start the test environment container", log_ref, time.monotonic() - t0)
        self.started = True

        deadline = time.monotonic() + timeout
        state = "starting"
        while time.monotonic() < deadline:
            info = self._inspect(self.container)
            if info is None or not info["State"]["Running"]:
                state = "exited"
                break
            if self._responds():
                state = "up"
                break
            time.sleep(2)
        lp = _run(["docker", "logs", "--tail", "400", self.container], check=False, timeout=30)
        logs = REDACTOR.text((lp.stdout or "") + (lp.stderr or ""))
        log_file.write_text(f"$ clean test environment (db {self.db_name}, snapshot of the working tree)\n{db_log}\n{logs}")
        took = time.monotonic() - t0
        if state == "up":
            return EnvResult(True, f"production build serving on a fresh database ({took:.0f}s)", log_ref, took)
        code = 124 if state == "starting" else 1
        shaped = shape(logs, code, log_ref, limit=600)
        first = " | ".join(l.strip() for l in shaped.splitlines()[:4] if l.strip())
        reason = "timed out starting" if state == "starting" else "build or start failed"
        return EnvResult(False, f"{reason}: {first}"[:280], log_ref, took)

    def down(self) -> None:
        _run(["docker", "rm", "-f", "-v", self.container], check=False, timeout=60)
        self._drop_db(self.db_name)
        self.started = False

    def cleanup_stale(self) -> None:
        """Remove a test environment left behind by an interrupted run."""
        _run(["docker", "rm", "-f", "-v", self.container], check=False, timeout=60)
        db = self.stack.container("db")
        p = _run(["docker", "exec", db, "psql", "-U", "app", "-d", "postgres", "-Atc",
                  "SELECT datname FROM pg_database WHERE datname LIKE 'check\\_%'"], check=False, timeout=30)
        for name in (p.stdout or "").split():
            if name != self.db_name:
                self._drop_db(name)

    # ---------------------------------------------------------------- pieces
    def _snapshot(self) -> None:
        """Copy the working tree as git sees it (tracked + untracked, minus ignored)."""
        app = self.stack.project.app
        if self.snapshot_dir.exists():
            shutil.rmtree(self.snapshot_dir)
        self.snapshot_dir.mkdir(parents=True)
        p = subprocess.run(["git", "-C", str(app), "ls-files", "-co", "--exclude-standard", "-z"],
                           capture_output=True, text=True, check=True, env=clean_env())
        for rel in filter(None, p.stdout.split("\0")):
            src = app / rel
            if src.is_file():
                dst = self.snapshot_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def _create_db(self) -> str:
        db = self.stack.container("db")
        sql_admin = f'CREATE DATABASE "{self.db_name}" OWNER app;'
        grants = (f'GRANT CONNECT ON DATABASE "{self.db_name}" TO verifier_ro; '
                  "GRANT USAGE ON SCHEMA public TO verifier_ro; "
                  "ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public GRANT SELECT ON TABLES TO verifier_ro;")
        a = _run(["docker", "exec", db, "psql", "-U", "app", "-d", "postgres", "-c", sql_admin], check=False, timeout=30)
        b = _run(["docker", "exec", db, "psql", "-U", "app", "-d", self.db_name, "-c", grants], check=False, timeout=30)
        return f"$ create database {self.db_name}\n{a.stdout}{a.stderr}{b.stdout}{b.stderr}"

    def _drop_db(self, name: str) -> None:
        _run(["docker", "exec", self.stack.container("db"), "psql", "-U", "app", "-d", "postgres", "-c",
              f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);'], check=False, timeout=30)

    def _env(self, web: dict) -> dict[str, str]:
        """The dev container's env (kits included), repointed at the fresh database and this host."""
        env = dict(e.split("=", 1) for e in web["Config"].get("Env") or [] if "=" in e)
        db_url = f"postgres://app:app@db:5432/{self.db_name}"
        env.update({
            "DATABASE_URL": db_url,
            "WORKFLOW_POSTGRES_URL": db_url,
            "BETTER_AUTH_URL": BASE_URL,
            "TRUSTED_ORIGINS": BASE_URL,
            "NEXT_TELEMETRY_DISABLED": "1",
            "CI": "true",
            # Production rate-limits sign-ups per IP; every check signs up fresh users from one runner (F41).
            "AUTH_RATE_LIMIT": "off",
        })
        env.pop("NODE_ENV", None)  # `next build` / `next start` set production themselves
        return env

    def _responds(self) -> bool:
        js = (f"fetch('{BASE_URL}/',{{redirect:'manual',signal:AbortSignal.timeout(5000)}})"
              ".then(r=>process.exit(r.status<500?0:1)).catch(()=>process.exit(1))")
        p = _run(["docker", "exec", self.stack.container("runner"), "node", "-e", js], check=False, timeout=20)
        return p.returncode == 0

    @staticmethod
    def _inspect(name: str) -> dict | None:
        p = _run(["docker", "inspect", name], check=False, timeout=30)
        if p.returncode != 0:
            return None
        try:
            return json.loads(p.stdout)[0]
        except (json.JSONDecodeError, IndexError):
            return None
