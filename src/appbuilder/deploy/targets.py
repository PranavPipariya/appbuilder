"""Deploy targets behind one interface (brief §7.3): Fly.io (parity) and Vercel (ecosystem),
both on Neon Postgres with a database branch per preview.

Provider credentials live in ~/.appbuilder/deploy.env (FLY_API_TOKEN, VERCEL_TOKEN,
NEON_API_KEY), are read by the harness only, and are passed only to the provider CLI / API
calls here — never to a project container. All provider commands are in this file so they can
be adjusted in one place; they were written against Vercel CLI 46 (checked) and the Fly and Neon
interfaces as documented (not exercised: no accounts yet).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from dotenv import dotenv_values

from ..config import HOME, TEMPLATE_DIR, clean_env
from ..redact import REDACTOR
from ..workspace import Project

DEPLOY_ENV = HOME / "deploy.env"


def deploy_secrets() -> dict[str, str]:
    vals = {k: v for k, v in (dotenv_values(DEPLOY_ENV) if DEPLOY_ENV.exists() else {}).items() if v}
    for k in ("FLY_API_TOKEN", "VERCEL_TOKEN", "NEON_API_KEY", "NEON_PROJECT_ID"):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    for k, v in vals.items():
        REDACTOR.add(k, v)
    return vals


class DeployError(RuntimeError):
    pass


def _cli(args: list[str], *, env: dict[str, str], input: str | None = None, timeout: int = 900, cwd: Path | None = None) -> str:
    p = subprocess.run(args, capture_output=True, text=True, env=env, input=input, timeout=timeout, cwd=cwd)
    out = REDACTOR.text((p.stdout or "") + (p.stderr or ""))
    if p.returncode != 0:
        raise DeployError(f"`{' '.join(args[:3])}` failed: {out[-800:]}")
    return out


@dataclass
class Preflight:
    ok: bool
    account: str = ""
    problems: list[str] = field(default_factory=list)


@dataclass
class Env:
    kind: str                 # preview | production
    url: str
    app: str
    db_branch: str | None = None
    database_url: str | None = None   # direct (non-pooled) URL for migrations; never shown


# ------------------------------------------------------------------ Neon

class Neon:
    API = "https://console.neon.tech/api/v2"

    def __init__(self, api_key: str) -> None:
        self.key = api_key

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        import urllib.error
        req = urllib.request.Request(self.API + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                raw = e.read().decode("utf-8", errors="replace")
                detail = (json.loads(raw).get("message") or raw)[:300]
            except Exception:
                pass
            raise DeployError(f"Neon API {e.code}: {detail or e.reason}") from e

    def create_project(self, name: str) -> dict:
        d = self._req("POST", "/projects", {"project": {"name": name, "pg_version": 18}})
        return {"project_id": d["project"]["id"], "branch_id": d["branch"]["id"], "uri": d["connection_uris"][0]["connection_uri"]}

    def prune_throwaway_branches(self, project_id: str, *, keep: set[str] = frozenset()) -> int:
        """Delete stale preview-*, migrate-*, and app-smoke-* branches so Neon's branch cap doesn't block deploys."""
        removed = 0
        for b in self._req("GET", f"/projects/{project_id}/branches").get("branches", []):
            name = b.get("name") or ""
            if b.get("primary") or name in keep:
                continue
            if name.startswith(("preview-", "migrate-", "app-smoke-")):
                try:
                    self.delete_branch(project_id, b["id"])
                    removed += 1
                except DeployError:
                    pass
        return removed

    def create_branch(self, project_id: str, name: str, parent_id: str | None = None) -> dict:
        branch: dict = {"name": name}
        if parent_id:
            branch["parent_id"] = parent_id
        try:
            d = self._req("POST", f"/projects/{project_id}/branches", {"branch": branch, "endpoints": [{"type": "read_write"}]})
        except DeployError as e:
            if "422" in str(e) and self.prune_throwaway_branches(project_id, keep={name}):
                d = self._req("POST", f"/projects/{project_id}/branches", {"branch": branch, "endpoints": [{"type": "read_write"}]})
            else:
                raise
        uri = d["connection_uris"][0]["connection_uri"]
        return {"branch_id": d["branch"]["id"], "uri": uri, "pooled_uri": _pooled(uri)}

    def delete_branch(self, project_id: str, branch_id: str) -> None:
        self._req("DELETE", f"/projects/{project_id}/branches/{branch_id}")

    def app_branch(self, project_id: str, app: str) -> dict:
        """Use an existing Neon project: each app gets its own branch (`app-<slug>`) as its production
        database; previews and migration dry-runs branch from it."""
        name = f"app-{app}"
        b = self.find_branch(project_id, name)
        if b is None:
            made = self.create_branch(project_id, name)
            # A new branch is a copy of its parent, so it carries the parent's tables (another app's users,
            # its migration journal). Give this app an empty database before its first migration (F79).
            _empty_database(made["uri"])
            return {"project_id": project_id, "branch_id": made["branch_id"], "uri": made["uri"]}
        d = self._req("GET", f"/projects/{project_id}/connection_uri?branch_id={b['id']}&database_name=neondb&role_name=neondb_owner")
        return {"project_id": project_id, "branch_id": b["id"], "uri": d["uri"]}

    def find_branch(self, project_id: str, name: str) -> dict | None:
        d = self._req("GET", f"/projects/{project_id}/branches")
        return next((b for b in d.get("branches", []) if b.get("name") == name), None)


def _empty_database(uri: str, tries: int = 6) -> None:
    """Drop everything in a freshly created branch (only ever called on a branch made seconds ago)."""
    sql = "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; DROP SCHEMA IF EXISTS drizzle CASCADE;"
    last = ""
    for _ in range(tries):   # a new branch's endpoint can take a few seconds to accept connections
        p = subprocess.run(["docker", "run", "--rm", "-e", "PGURL", "postgres:18-alpine", "sh", "-c",
                            f'psql "$PGURL" -v ON_ERROR_STOP=1 -c "{sql}"'],
                           capture_output=True, text=True, env={**clean_env(), "PGURL": uri}, timeout=120)
        if p.returncode == 0:
            return
        last = (p.stderr or p.stdout)[-300:]
        time.sleep(5)
    raise DeployError(f"couldn't prepare the new database branch: {last}")


def _pooled(uri: str) -> str:
    # Neon's pooled endpoint is the same host with -pooler after the endpoint id.
    if "-pooler." in uri:
        return uri
    return re.sub(r"@(ep-[^.]+)\.", r"@\1-pooler.", uri, count=1)


# ------------------------------------------------------------------ targets

class DeployTarget(Protocol):
    name: str

    def preflight(self) -> Preflight: ...
    def provision(self, project: Project) -> dict: ...
    def deploy_preview(self, project: Project, sha: str, database_url: str) -> Env: ...
    def deploy_production(self, project: Project, sha: str, database_url: str) -> Env: ...
    def teardown_preview(self, env: Env) -> None: ...
    def attach_domain(self, env: Env, domain: str) -> list[str]: ...


def is_public(url: str) -> bool:
    """True when the site answers without Vercel's login wall."""
    import urllib.error

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        r = urllib.request.build_opener(NoRedirect).open(url + "/sign-in", timeout=15)
        body, code, loc = r.read(4000).decode("utf-8", "ignore"), r.status, ""
    except urllib.error.HTTPError as e:
        body, code, loc = e.read(4000).decode("utf-8", "ignore"), e.code, e.headers.get("location") or ""
    except Exception:
        return False
    if "Vercel Authentication" in body or "vercel.com/sso" in loc or "_vercel_sso" in loc or code in (401, 403):
        return False
    # Anything else is reachable by the public. A 5xx here is the app's health (the smoke test's job), not a
    # login wall; treating it as "not public" picked the protected team URL over the real one (F85).
    return True


VERCEL_MIN = (47, 2, 2)


class VercelTarget:
    """Vercel: native Next.js, preview URLs; the preview is the authoritative verification env."""

    name = "vercel"

    def __init__(self, secrets: dict[str, str]) -> None:
        self.token = secrets.get("VERCEL_TOKEN", "")
        self.env = clean_env(VERCEL_TOKEN=self.token) if self.token else clean_env()
        self._env_names: dict[str, set[str]] = {}

    def preflight(self) -> Preflight:
        # A VERCEL_TOKEN in deploy.env wins; otherwise the user's own `vercel login` session works too.
        try:
            ver = _cli(["vercel", "--version"], env=self.env, timeout=60).strip().splitlines()[-1]
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", ver)
            if m and tuple(map(int, m.groups())) < VERCEL_MIN:
                # Vercel's API refuses old CLIs halfway through the upload (F71: 46.0.0 vs 47.2.2 required).
                return Preflight(ok=False, problems=[f"Vercel CLI {m.group(0)} is too old for Vercel's API; update it with "
                                                     "`npm i -g vercel@latest`, then /deploy again"])
            lines = [l.strip() for l in _cli(["vercel", "whoami"], env=self.env, timeout=60).splitlines() if l.strip()]
            who = next((l for l in reversed(lines) if not l.startswith(("Vercel CLI", ">"))), lines[-1] if lines else "")
            return Preflight(ok=True, account=who)
        except (DeployError, FileNotFoundError) as e:
            hint = "" if self.token else " (no VERCEL_TOKEN in ~/.appbuilder/deploy.env and no `vercel login` session)"
            return Preflight(ok=False, problems=[f"{e}{hint}"])

    def provision(self, project: Project) -> dict:
        _cli(["vercel", "link", "--yes", "--project", project.slug], env=self.env, cwd=project.app)
        return {"vercel_project": project.slug}

    def _set_env(self, project: Project, name: str, value: str, target: str) -> None:
        # Non-interactive form: value on stdin, `--yes` answers "which Git branch?" (all of them) for previews,
        # `--force` overwrites. Without a terminal, CLI 68 stopped at that question and exited 0 having added
        # nothing, so a preview ran with no DATABASE_URL and answered 500 (F82). Never trust the exit code: check.
        _cli(["vercel", "env", "add", name, "--environment", target, "--yes", "--force", "--sensitive"],
             env=self.env, input=value, cwd=project.app)
        self._env_names.setdefault(target, set()).add(name)

    def _check_env(self, project: Project, target: str) -> None:
        listed = _cli(["vercel", "env", "ls", target], env=self.env, cwd=project.app)
        rows = [l.split() for l in listed.splitlines()]
        present = {r[0] for r in rows if r and any(target.lower() in c.lower() for c in r[1:])}
        missing = sorted(self._env_names.get(target, set()) - present)
        if missing:
            raise DeployError(f"Vercel didn't keep these {target} variables: {', '.join(missing)} (names only); deploy stopped")

    def _deploy(self, project: Project, database_url: str, prod: bool) -> str:
        target = "production" if prod else "preview"
        self._set_env(project, "DATABASE_URL", _pooled(database_url), target)
        # The template pins pnpm 12 via "packageManager"; Vercel honours it only with Corepack on. Without it,
        # Vercel picks pnpm 9/10 from lockfileVersion 9.0, which doesn't know pnpm 12's settings (F55).
        self._set_env(project, "ENABLE_EXPERIMENTAL_COREPACK", "1", target)
        for k, v in project.secrets().items():
            self._set_env(project, k, v, target)
        self._check_env(project, target)
        # Always name the environment: CLI 68 made a *production* deployment of a new project's first
        # `vercel deploy`, which ran without production settings and answered 500 (F93). Read the deployment
        # from the JSON, not by scraping URLs (the last URL printed was the production alias).
        out = _cli(["vercel", "deploy", "--yes", "--environment", target, "--json"], env=self.env, cwd=project.app)
        deployment = ""
        m = re.search(r"\{.*\}", out, re.S)
        if m:
            try:
                d = json.loads(m.group(0)).get("deployment") or {}
                deployment = d.get("url") or ""
                if d.get("readyState") not in (None, "READY"):
                    raise DeployError(f"Vercel deployment isn't ready: {d.get('readyState')}")
                got = d.get("target") or "preview"
                if got != target:
                    raise DeployError(f"Vercel made a {got} deployment when {target} was asked for; stopped")
            except json.JSONDecodeError:
                deployment = ""
        if not deployment:
            urls = re.findall(r"https://[a-z0-9-]+-[a-z0-9]{9}-[a-z0-9-]+\.vercel\.app", out) or re.findall(r"https://[a-z0-9.-]+\.vercel\.app", out)
            if not urls:
                raise DeployError(f"no deployment URL in vercel output: {out[-300:]}")
            deployment = urls[-1]
        if not deployment.startswith("http"):
            deployment = "https://" + deployment
        return self.public_url(deployment) if prod else deployment

    def public_url(self, deployment: str, wait_s: int = 90) -> str:
        """The production domain anyone can open, not a URL behind Vercel's login. The team-scoped alias
        (`<app>-<team>-projects.vercel.app`) is protected, and the public one (`<app>-xx.vercel.app`) can appear
        a few seconds after the deploy returns, so look until a public alias answers (F72)."""
        deadline, fallback = time.time() + wait_s, deployment
        while True:
            try:
                out = _cli(["vercel", "inspect", deployment], env=self.env, timeout=120)
            except DeployError:
                out = ""
            aliases = sorted({u for u in re.findall(r"https://[a-z0-9.-]+\.vercel\.app", out) if u != deployment}, key=len)
            fallback = aliases[0] if aliases else fallback
            for u in aliases:
                if is_public(u):
                    return u
            if time.time() > deadline:
                return fallback
            time.sleep(5)

    def deploy_preview(self, project: Project, sha: str, database_url: str) -> Env:
        return Env(kind="preview", url=self._deploy(project, database_url, False), app=project.slug)

    def deploy_production(self, project: Project, sha: str, database_url: str) -> Env:
        return Env(kind="production", url=self._deploy(project, database_url, True), app=project.slug)

    def teardown_preview(self, env: Env) -> None:
        # CLI 68 refuses `--yes` from agents and waited forever for a confirmation; name the deployment instead (F86).
        subprocess.run(["vercel", "remove", env.url, "--confirm-name", env.url, "--safe"], capture_output=True, text=True,
                       env=self.env, timeout=120)

    def attach_domain(self, env: Env, domain: str) -> list[str]:
        out = _cli(["vercel", "domains", "add", domain, env.app], env=self.env)
        return [l.strip() for l in out.splitlines() if re.search(r"\b(A|CNAME|TXT)\b", l)]


class FlyTarget:
    """Fly.io: the same image that was verified locally is the image that ships."""

    name = "fly"

    def __init__(self, secrets: dict[str, str], org: str = "personal") -> None:
        self.token = secrets.get("FLY_API_TOKEN", "")
        self.env = clean_env(FLY_API_TOKEN=self.token) if self.token else clean_env()
        self.org = org

    def preflight(self) -> Preflight:
        if not self.token:
            return Preflight(ok=False, problems=["no FLY_API_TOKEN in ~/.appbuilder/deploy.env"])
        try:
            who = _cli(["fly", "auth", "whoami"], env=self.env, timeout=60).strip().splitlines()[-1]
            return Preflight(ok=True, account=who)
        except (DeployError, FileNotFoundError) as e:
            return Preflight(ok=False, problems=[str(e)])

    def fly_toml(self, app: str) -> str:
        return (f'app = "{app}"\nprimary_region = "iad"\n\n[deploy]\n  release_command = "pnpm db:migrate"\n\n'
                '[processes]\n  web = "pnpm start -p 3000 -H 0.0.0.0"\n\n[http_service]\n  internal_port = 3000\n'
                '  force_https = true\n  processes = ["web"]\n  auto_stop_machines = "stop"\n  min_machines_running = 0\n')

    def provision(self, project: Project) -> dict:
        _cli(["fly", "apps", "create", project.slug, "--org", self.org], env=self.env)
        return {"fly_app": project.slug}

    def build_image(self, project: Project, sha: str, app: str) -> str:
        tag = f"registry.fly.io/{app}:{sha[:12]}"
        _cli(["docker", "build", "-q", "-t", tag, "-f", str(TEMPLATE_DIR / "docker" / "prod.Dockerfile"), str(project.app)], env=clean_env(), timeout=1800)
        return tag

    def _deploy(self, project: Project, app: str, sha: str, database_url: str) -> str:
        cfg = project.harness / "deploy" / f"fly-{app}.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(self.fly_toml(app))
        secrets = {"DATABASE_URL": database_url, **project.secrets(), "BETTER_AUTH_URL": f"https://{app}.fly.dev"}
        _cli(["fly", "secrets", "import", "-a", app, "--stage"], env=self.env, input="".join(f"{k}={v}\n" for k, v in secrets.items()))
        tag = self.build_image(project, sha, app)
        _cli(["fly", "auth", "docker"], env=self.env)
        _cli(["docker", "push", tag], env=clean_env(), timeout=1800)
        _cli(["fly", "deploy", "-a", app, "-c", str(cfg), "--image", tag, "--yes"], env=self.env, timeout=1800)
        return f"https://{app}.fly.dev"

    def deploy_preview(self, project: Project, sha: str, database_url: str) -> Env:
        app = f"{project.slug}-pr-{sha[:7]}"
        subprocess.run(["fly", "apps", "create", app, "--org", self.org], capture_output=True, text=True, env=self.env)
        return Env(kind="preview", url=self._deploy(project, app, sha, database_url), app=app)

    def deploy_production(self, project: Project, sha: str, database_url: str) -> Env:
        return Env(kind="production", url=self._deploy(project, project.slug, sha, database_url), app=project.slug)

    def teardown_preview(self, env: Env) -> None:
        subprocess.run(["fly", "apps", "destroy", env.app, "--yes"], capture_output=True, text=True, env=self.env)

    def attach_domain(self, env: Env, domain: str) -> list[str]:
        _cli(["fly", "certs", "add", domain, "-a", env.app], env=self.env)
        out = _cli(["fly", "certs", "show", domain, "-a", env.app], env=self.env)
        return [l.strip() for l in out.splitlines() if re.search(r"\b(A|AAAA|CNAME)\b", l)]


def make_target(name: str, secrets: dict[str, str] | None = None) -> DeployTarget:
    secrets = deploy_secrets() if secrets is None else secrets
    return FlyTarget(secrets) if name == "fly" else VercelTarget(secrets)
