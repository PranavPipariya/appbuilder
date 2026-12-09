"""The per-project Docker stack: images, bring-up, health, teardown, isolation checks.

One stack runs at a time (4 GB VM). The OpenRouter key never reaches a container:
compose is invoked with a scrubbed env plus project values only, and every bring-up
asserts that only ./app is bind-mounted and no harness secret is in any container env.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .config import TEMPLATE_DIR, clean_env, load_openrouter_key
from .workspace import Project


def kit_env(project):
    from .kits import compose_env
    return compose_env(project)

LABEL_PROJECT = "com.docker.compose.project"
PREFIX = "ab-"


class StackError(RuntimeError):
    pass


def _run(args: list[str], *, env: dict[str, str] | None = None, timeout: int = 600, check: bool = True) -> subprocess.CompletedProcess:
    p = subprocess.run(args, capture_output=True, text=True, env=env or clean_env(), timeout=timeout)
    if check and p.returncode != 0:
        raise StackError(f"{' '.join(args[:4])} failed: {(p.stderr or p.stdout).strip()[-800:]}")
    return p


def template_version() -> str:
    """Content hash of everything baked into the images."""
    h = hashlib.sha256()
    for rel in ("docker/app.Dockerfile", "docker/runner.Dockerfile", "docker/playwright.config.ts",
                "app/package.json", "app/pnpm-lock.yaml", "app/pnpm-workspace.yaml"):
        h.update(rel.encode())
        h.update((TEMPLATE_DIR / rel).read_bytes())
    return h.hexdigest()[:12]


def ensure_images(progress=lambda msg: None) -> str:
    tag = template_version()
    for name, dockerfile, context in (("appbuilder-app", "app.Dockerfile", TEMPLATE_DIR / "app"),
                                       ("appbuilder-runner", "runner.Dockerfile", TEMPLATE_DIR / "docker")):
        if _run(["docker", "image", "inspect", f"{name}:{tag}"], check=False).returncode != 0:
            progress(f"building {name}:{tag}")
            _run(["docker", "build", "-q", "-t", f"{name}:{tag}", "-f", str(TEMPLATE_DIR / "docker" / dockerfile), str(context)], timeout=1800)
    return tag


@dataclass
class Stack:
    project: Project

    @property
    def name(self) -> str:
        return PREFIX + self.project.slug

    def container(self, service: str) -> str:
        return f"{self.name}-{service}-1"

    def _env(self) -> dict[str, str]:
        meta = self.project.meta
        return clean_env(
            PROJECT=self.name,
            APP_PORT=str(meta["port"]),
            TEMPLATE_VERSION=meta.get("template_version") or template_version(),
            **kit_env(self.project),
            **({"WEB_COMMAND": meta["web_command"]} if meta.get("web_command") else {}),
            **self.project.secrets(),
        )

    def compose(self, *args: str, timeout: int = 600, check: bool = True) -> subprocess.CompletedProcess:
        return _run(["docker", "compose", "-p", self.name, "-f", str(self.project.root / "compose.yaml"), *args],
                    env=self._env(), timeout=timeout, check=check)

    # ---- lifecycle
    def up(self, progress=lambda msg: None, health_timeout: int = 240) -> None:
        tag = ensure_images(progress)
        self.project.update_meta(template_version=tag)
        stop_other_stacks(except_name=self.name, progress=progress)
        progress("starting containers")
        self.compose("up", "-d", "--remove-orphans")
        try:
            self.wait_healthy("web", health_timeout, progress)
        except StackError:
            # A stopped-and-restarted web container can keep failing its start command while a fresh one from
            # the same config works (F83: migrate exited 1 with no message until the container was recreated).
            progress("web didn't come up; recreating it once")
            self.compose("up", "-d", "--force-recreate", "--no-deps", "web")
            self.wait_healthy("web", health_timeout, progress)
        self.assert_isolated()

    def down(self, volumes: bool = False) -> None:
        self.compose("down", *(["-v"] if volumes else []), check=False)

    def stop(self) -> None:
        self.compose("stop", check=False)

    def health(self, service: str) -> str:
        p = _run(["docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", self.container(service)], check=False)
        return p.stdout.strip() if p.returncode == 0 else "missing"

    def wait_healthy(self, service: str, timeout: int, progress=lambda msg: None) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self.health(service)
            if status == "healthy":
                return
            if status in ("exited", "dead", "missing", "unhealthy"):
                break
            time.sleep(2)
        raise StackError(f"{service} not healthy (status: {self.health(service)}). Last logs:\n{self.logs(service, 30)}")

    def status(self) -> dict[str, str]:
        return {svc: self.health(svc) for svc in ("db", "web", "runner")}

    def logs(self, service: str, tail: int = 100) -> str:
        return self.compose("logs", "--no-color", "--tail", str(tail), service, check=False).stdout

    # ---- isolation (A#21, user edit 4)
    def assert_isolated(self) -> None:
        key = load_openrouter_key()
        for svc in ("db", "web", "runner"):
            info = json.loads(_run(["docker", "inspect", self.container(svc)]).stdout)[0]
            env = "\n".join(info["Config"].get("Env") or [])
            if key in env or "OPENROUTER" in env:
                raise StackError(f"isolation violated: OpenRouter key visible in {svc} env")
            binds = [m for m in info.get("Mounts", []) if m.get("Type") == "bind"]
            allowed = {str(self.project.app.resolve())}
            bad = [m["Source"] for m in binds if str(Path(m["Source"]).resolve()) not in allowed]
            if bad:
                raise StackError(f"isolation violated: {svc} bind-mounts {bad}; only app/ may be mounted")
            if svc != "web" and binds:
                raise StackError(f"isolation violated: {svc} has bind mounts {[m['Source'] for m in binds]}")


def running_stacks() -> list[str]:
    p = _run(["docker", "ps", "--format", '{{.Label "' + LABEL_PROJECT + '"}}'], check=False)
    return sorted({n for n in p.stdout.split() if n.startswith(PREFIX)})


def stop_other_stacks(except_name: str, progress=lambda msg: None) -> None:
    for name in running_stacks():
        if name != except_name:
            progress(f"stopping {name} (one stack at a time)")
            _run(["docker", "compose", "-p", name, "stop"], check=False)
