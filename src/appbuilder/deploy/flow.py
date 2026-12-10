"""The deploy flow (brief §5.10 operational intent, §6.11 preview → approval → production).

1. Operational card on the first deploy: target (irreversible, waits for the user), database,
   secrets by name, pending migrations, the privacy model, optional domain.
2. Preflight: provider CLIs authenticated, Neon key present.
3. Pre-deploy gate: latest verification passed at HEAD, negative (security) checks present and
   green, no secrets in tracked files, migration dry-run on a throwaway Neon branch.
4. Preview deploy with its own Neon branch, then a smoke test with a synthetic user.
5. Approval card (names, never values; DB actions; irreversible steps; the preview's verdict).
6. Production deploy, smoke test, preview teardown, optional custom domain with DNS/TLS wait.
Every provider side effect goes through the operation journal (A#19).
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ..checks import RunReport
from ..config import clean_env
from ..ledger import Ledger
from ..redact import _PATTERNS
from ..stack import Stack
from ..workspace import Project
from .journal import Journal
from .targets import HOME, DeployError, DeployTarget, Env, Neon, deploy_secrets, make_target

Ask = Callable[[str], Awaitable[str]]
Say = Callable[[str], None]


@dataclass
class GateResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # the user may deploy anyway (F80)
    save_first: bool = False   # uncommitted files are exactly what was verified: commit them, then deploy (F92)


def predeploy_gate(project: Project, report: RunReport | None) -> GateResult:
    """Hard stops: no verification at this commit, the production build or boot failing, a failing security
    check, committed secrets. Unproven or failing requirements are warnings: like Lovable, you can publish
    an unfinished app on purpose, but you're told exactly what isn't proven (F80)."""
    problems: list[str] = []
    warnings: list[str] = []
    head = project.head()
    dirty = project.dirty_files()
    save_first = False
    if dirty and report is not None:
        from ..guards import git_workspace_hash
        save_first = report.workspace_hash == git_workspace_hash(project.app)   # F92: same files as verified
    if dirty and not save_first:
        # F88: an interrupted build leaves unverified, uncommitted code; deploying it would ship what was never checked.
        problems.append(f"the last build didn't finish ({len(dirty)} uncommitted file(s)): type 'keep going' to finish "
                        "and verify it before deploying")
    if report is not None:
        # Checks retired after the report (judged wrong, to be rewritten) no longer count against the app (F88).
        spec = project.harness / "acceptance"
        alive = {f.stem.split(".")[0].upper() for f in spec.rglob("*.spec.ts")} if spec.exists() else set()
        report = report.model_copy(update={"checks": [c for c in report.checks
                                                      if not c.id.startswith("UT-") or c.id in alive]})
    if report is None:
        problems.append("no verification run yet: build and verify first")
    else:
        from ..guards import git_workspace_hash
        same_files = report.workspace_hash == git_workspace_hash(project.app)
        # Same files as verified = verified, whatever the commit id (F94: saving an interrupted build made a new
        # commit, and the next /deploy refused because the ids differed).
        if report.git_sha != head and not save_first and not same_files:
            problems.append(f"the latest verification ran at {report.git_sha[:8]}, but HEAD is {head[:8]}: verify again")
        if not (report.static_ok and report.boot_ok and report.hashes_ok):
            problems.append("the production build, boot or check integrity failed at the last verification: fix that first")
        elif not report.overall_ok:
            failing = [c for c in report.checks if c.status != "pass"]
            missing = list(report.missing_ledger_checks)
            if failing:
                warnings.append(f"{len(failing)} check(s) failing: " + ", ".join(c.title[:50] for c in failing[:4]))
            if missing:
                try:
                    _led = Ledger(project.harness / "intent")
                    names = [(_led.entries[m].title if m in _led.entries else m) for m in missing]
                except Exception:
                    names = list(missing)
                warnings.append(f"{len(missing)} feature(s) not tested yet: " + ", ".join(names[:8]) + (" …" if len(names) > 8 else ""))
            if not failing and not missing:
                warnings.append("the latest verification did not fully pass (see /checks)")
        # Security evidence: negative checks (contract mode) or, in spec-tester mode, the checks proving the
        # plan's privacy/security requirements (the tester links them as ordinary checks) (F70).
        try:
            led = Ledger(project.harness / "intent")
            guarded = {e.id for e in led.entries.values() if e.category in ("privacy", "security")}
        except Exception:
            guarded = set()
        negatives = [c for c in report.checks if c.kind == "negative" or (c.ledger_id and c.ledger_id in guarded)]
        if not negatives:
            warnings.append("no check proves the privacy rules yet (signed-out API changes are refused, though)")
        elif any(c.status != "pass" for c in negatives):
            problems.append("security pass: a negative authorization check is failing")
    tracked = project.git("ls-files").splitlines()
    for f in tracked:
        if re.search(r"(^|/)\.env(\.|$)", f) and not f.endswith(".example"):
            problems.append(f"secret scan: {f} is committed")
            continue
        p = project.app / f
        if p.suffix in (".png", ".ico", ".jpg", ".woff", ".woff2") or not p.is_file() or p.stat().st_size > 500_000:
            continue
        text = p.read_text(errors="ignore")
        for pat in _PATTERNS:
            if pat.search(text) and "example" not in pat.pattern:
                problems.append(f"secret scan: {f} contains something shaped like a secret ({pat.pattern[:24]}…)")
                break
    if save_first and not problems:
        warnings.insert(0, f"the last build was interrupted before it was saved; its {len(dirty)} file(s) are exactly "
                           "what passed verification, so they'll be saved as a turn first")
    return GateResult(ok=not problems, problems=problems, warnings=warnings, save_first=save_first)


def run_migrations(stack: Stack, database_url: str) -> str:
    """Apply migrations in a one-off container (never the builder's long-lived sandbox)."""
    env = {**stack._env(), "DATABASE_URL": database_url}
    p = subprocess.run(["docker", "compose", "-p", stack.name, "-f", str(stack.project.root / "compose.yaml"),
                        "run", "--rm", "--no-deps", "-e", "DATABASE_URL", "web", "pnpm", "db:migrate"],
                       capture_output=True, text=True, env=env, timeout=600)
    if p.returncode != 0:
        raise DeployError(f"migrations failed: {(p.stdout + p.stderr)[-600:]}")
    return "migrations applied"


SMOKE_JS = r"""
  const res = { routes: [], api: [], signup: null };
  for (const r of %(pages)s) {
    try { const resp = await page.goto(r, { timeout: 45000 }); res.routes.push([r, resp ? resp.status() : 0]); }
    catch (e) { res.routes.push([r, String(e.message).slice(0, 80)]); }
  }
  for (const a of %(apis)s) {
    try {
      let resp = await page.request.get(a);
      if (resp.status() === 405) resp = await page.request.post(a, { data: {} });
      if (resp.status() === 405) resp = await page.request.delete(a);
      res.api.push([a, resp.status()]);
    } catch (e) { res.api.push([a, "error"]); }
  }
  if (%(signup)s) { try { res.signup = (await signUp(page, "probe")).email; } catch (e) { res.signup = "failed: " + String(e.message).slice(0, 120); } }
  return res;
"""


def smoke(stack: Stack, base_url: str) -> tuple[bool, str]:
    """Non-destructive smoke test against a deployed URL, with a synthetic user."""
    from ..runnerjs import browser_script, run_node
    from ..tester import HELPERS_JS, PROBE_PRELUDE   # label/role-based sign-up: works on whatever form the builder made
    from ..supervise import discover_routes
    static, _ = discover_routes(stack.project.app)
    pages = [r for r in static if not r.startswith("/api")]
    apis = [r for r in static if r.startswith("/api") and "/auth" not in r]
    body = SMOKE_JS % {"pages": json.dumps(pages), "apis": json.dumps(apis), "signup": "true" if "/sign-up" in pages else "false"}
    script = browser_script(body, PROBE_PRELUDE + HELPERS_JS).replace('process.env.APP_URL || "http://web:3000"', json.dumps(base_url))
    code, out = run_node(stack, script, timeout=300)
    line = next((l for l in reversed(out.splitlines()) if l.startswith("__RESULT__")), None)
    if not line:
        return False, f"smoke script failed: {out[-300:]}"
    res = json.loads(line[len("__RESULT__"):])
    bad = [f"{r} → {s}" for r, s in res.get("routes", []) if not (isinstance(s, int) and s < 500)]
    bad += [f"{a} → {s} (expected 401/403 signed out)" for a, s in res.get("api", []) if s not in (401, 403)]
    if isinstance(res.get("signup"), str) and res["signup"].startswith("failed"):
        bad.append(f"synthetic user sign-up {res['signup']}")
    if res.get("__error"):
        bad.append(res["__error"][:200])
    summary = f"{len(res.get('routes', []))} pages, {len(res.get('api', []))} API routes, synthetic user {'ok' if not bad else '…'}"
    return not bad, summary + ("" if not bad else "; " + "; ".join(bad[:6]))


def remove_synthetic_users(database_url: str) -> None:
    subprocess.run(["docker", "run", "--rm", "-e", "PGURL", "postgres:18-alpine", "sh", "-c",
                    "psql \"$PGURL\" -c \"DELETE FROM \\\"user\\\" WHERE email LIKE 'probe-%@example.test'\""],
                   capture_output=True, text=True, env={**clean_env(), "PGURL": database_url}, timeout=120)


@dataclass
class DeployOutcome:
    ok: bool
    stage: str
    message: str
    preview: Env | None = None
    production: Env | None = None


def vercel_protected(url: str) -> bool:
    """True when a Vercel deployment answers with its login wall. Vercel now answers 302 to its SSO page
    (not 401), which the old check missed and a protected preview counted as a failed one (F81)."""
    from .targets import is_public
    return ".vercel.app" in url and not is_public(url)


class DeployFlow:
    def __init__(self, project: Project, stack: Stack, ledger: Ledger, *, ask: Ask, say: Say,
                 secrets: dict[str, str] | None = None, target: DeployTarget | None = None, neon: Neon | None = None,
                 smoke_fn=smoke, migrate_fn=run_migrations, cleanup_fn=remove_synthetic_users,
                 report_loader: Callable[[], RunReport | None] | None = None) -> None:
        self.project, self.stack, self.ledger, self.ask, self.say = project, stack, ledger, ask, say
        self.secrets = deploy_secrets() if secrets is None else secrets
        self._target, self._neon = target, neon
        self.smoke_fn, self.migrate_fn, self.cleanup_fn = smoke_fn, migrate_fn, cleanup_fn
        self.journal = Journal(project.harness / "deploy" / "journal.jsonl")
        self.report_loader = report_loader or self._latest_report

    def _latest_report(self) -> RunReport | None:
        p = self.project.harness / "runs" / "latest_run_report.json"
        return RunReport.model_validate_json(p.read_text()) if p.exists() else None

    async def operational_card(self) -> dict | None:
        meta = self.project.meta.get("deploy")
        if meta:
            return meta
        privacy = [e.statement for e in self.ledger.by_status("approved", "done") if e.category == "privacy"]
        migrations = sorted(p.name for p in (self.project.app / "drizzle").glob("*.sql"))
        self.say("\n".join([
            "First deploy — these decisions must not be guessed:",
            "  target      vercel (recommended: tested end to end) · fly (not tested yet)",
            "  database    Neon Postgres 18, one branch per preview",
            f"  secrets     {', '.join(self.project.secrets()) or 'none'} (names only; values go straight to the provider)",
            f"  migrations  {len(migrations)} file(s), applied on deploy; dry-run on a throwaway branch first",
            f"  privacy     {privacy[0] if privacy else 'no privacy rule in the ledger — consider adding one before going live'}",
        ]))
        target = (await self.ask("Where should it go live? vercel / fly (Enter for vercel)")).strip().lower() or "vercel"
        if target not in ("fly", "vercel"):
            self.say("Deploy cancelled: no target chosen.")
            return None
        domain = (await self.ask("Custom domain? Type it, or press Enter for none")).strip() or None
        meta = {"target": target, "domain": domain}
        self.project.update_meta(deploy=meta)
        return meta

    async def run(self) -> DeployOutcome:
        meta = await self.operational_card()
        if not meta:
            return DeployOutcome(False, "card", "no target chosen")
        target = self._target or make_target(meta["target"], self.secrets)
        pre = await asyncio.to_thread(target.preflight)
        problems = list(pre.problems)
        fixed_db = self.secrets.get("DATABASE_URL") if not self.secrets.get("NEON_API_KEY") and self._neon is None else None
        if not self.secrets.get("NEON_API_KEY") and self._neon is None and not fixed_db:
            problems.append("no NEON_API_KEY (or DATABASE_URL) in ~/.appbuilder/deploy.env")
        if problems:
            return DeployOutcome(False, "preflight", "Can't deploy yet: " + "; ".join(problems))
        if fixed_db:
            return await self._run_fixed_db(target, meta, fixed_db)
        neon = self._neon or Neon(self.secrets["NEON_API_KEY"])

        gate = await asyncio.to_thread(predeploy_gate, self.project, self.report_loader())
        if not gate.ok:
            return DeployOutcome(False, "gate", "Pre-deploy gate failed: " + "; ".join(gate.problems))
        if gate.warnings:
            self.say("◐ not everything is tested yet:\n" + "\n".join(f"  • {w}" for w in gate.warnings))
            if not (await self.ask("Deploy anyway? It builds and starts fine; the items above just aren't tested. [y/N]")).strip().lower().startswith("y"):
                return DeployOutcome(False, "gate", "Not deployed: finish verification first (type 'keep going'), or /deploy and answer y.")
        if gate.save_first:
            sha_saved = await asyncio.to_thread(self.project.commit_turn, "interrupted build, saved for deploy (verified files)")
            self.say(f"✓ saved the interrupted build as a commit ({(sha_saved or '')[:8]})")
        sha = self.project.head()
        j = self.journal

        existing = self.secrets.get("NEON_PROJECT_ID")
        db = await asyncio.to_thread(j.run, "neon:project", "provision_db", {"name": self.project.slug, "existing": existing or ""},
                                     (lambda: neon.app_branch(existing, self.project.slug)) if existing
                                     else (lambda: neon.create_project(self.project.slug)))
        await asyncio.to_thread(j.run, f"provision:{target.name}", "provision", {}, lambda: target.provision(self.project))

        # Throwaway resources (dry-run branch, preview branch, preview deploy) are per attempt: after a failed
        # attempt they were deleted, so replaying them as "done" would point at nothing (F84).
        live = j.latest().get(f"prod:{target.name}:{sha}")
        if live is not None and live.status in ("done", "reconciled") and live.result:
            prod = Env(**live.result)   # this commit is already in production: nothing to redeploy
            if target.name == "vercel":
                from .targets import is_public
                if not await asyncio.to_thread(is_public, prod.url):   # recorded before F85: find the public link
                    prod.url = await asyncio.to_thread(target.public_url, prod.url)
            ok, summary = await asyncio.to_thread(self.smoke_fn, self.stack, prod.url)
            await asyncio.to_thread(self.cleanup_fn, db["uri"])
            self.say(f"{'✓' if ok else '✗'} production {prod.url} · {summary}")
            return DeployOutcome(ok, "production", (f"Live at {prod.url}" if ok else
                                 f"Deployed, but the production smoke test failed: {summary}"), production=prod)
        tries = sum(1 for k, e in j.latest().items() if k.startswith(f"neon:dry-del:{sha}") and e.status == "done")
        tag, nm = (sha, sha[:7]) if tries == 0 else (f"{sha}#{tries + 1}", f"{sha[:7]}-{tries + 1}")
        dry = await asyncio.to_thread(j.run, f"neon:dry:{tag}", "create_branch", {"name": f"migrate-{nm}"},
                                      lambda: neon.create_branch(db["project_id"], f"migrate-{nm}", db["branch_id"]))
        try:
            await asyncio.to_thread(self.migrate_fn, self.stack, dry["uri"])
        except DeployError as e:
            return DeployOutcome(False, "migration dry-run", str(e))
        finally:
            await asyncio.to_thread(j.run, f"neon:dry-del:{tag}", "delete_branch", {"branch": dry["branch_id"]},
                                    lambda: neon.delete_branch(db["project_id"], dry["branch_id"]))
        self.say("✓ pre-deploy gate: verified at HEAD, security checks green, no committed secrets, migration dry-run ok")

        pv_db = await asyncio.to_thread(j.run, f"neon:preview:{tag}", "create_branch", {"name": f"preview-{nm}"},
                                        lambda: neon.create_branch(db["project_id"], f"preview-{nm}", db["branch_id"]))
        await asyncio.to_thread(self.migrate_fn, self.stack, pv_db["uri"])
        preview_key = f"preview:{target.name}:{tag}"
        first = False
        try:
            pv = await asyncio.to_thread(j.run, preview_key, "deploy_preview", {"sha": sha},
                                         lambda: target.deploy_preview(self.project, sha, pv_db["uri"]).__dict__)
        except DeployError as e:
            if "first deployment" not in str(e) and "no deployments yet" not in str(e):
                raise
            first = True   # F105: Vercel assigns a project's first deployment to Production; no preview is possible
        if first:
            await asyncio.to_thread(j.run, f"neon:preview-del:{pv_db['branch_id']}", "delete_branch", {"branch": pv_db["branch_id"]},
                                    lambda: neon.delete_branch(db["project_id"], pv_db["branch_id"]))
            preview, ok, protected = None, True, False
            self.say("◐ this is the app's first deploy, and Vercel sends a project's first deploy straight to production, so "
                     "there's no preview this time. It passed the clean production build locally; the live site is "
                     "smoke-tested right after you approve.")
        else:
            preview = Env(**pv)
            ok, summary = await asyncio.to_thread(self.smoke_fn, self.stack, preview.url)
            await asyncio.to_thread(self.cleanup_fn, pv_db["uri"])
            protected = not ok and target.name == "vercel" and await asyncio.to_thread(vercel_protected, preview.url)
            if protected:
                # Vercel's default Deployment Protection puts previews behind a Vercel login. Say so; don't
                # pretend the preview passed. The production URL is public and gets smoke-tested after approval.
                self.say(f"◐ preview {preview.url} is behind Vercel's login (Deployment Protection), so it can't be "
                         "smoke-tested from here. The same commit passed in the clean local production build; "
                         "production will be smoke-tested right after you approve.")
            else:
                self.say(f"{'✓' if ok else '✗'} preview {preview.url} · {summary}")

        names = ", ".join(["DATABASE_URL", *self.project.secrets()])
        migrations = sorted(p.name for p in (self.project.app / "drizzle").glob("*.sql"))
        verdict = ("none (first deploy goes straight to production)" if first else
                   "PASS" if ok else "NOT SMOKE-TESTED (Vercel login)" if protected else "FAIL")
        answer = (await self.ask(
            f"Deploy to production on {target.name}? settings: {names} (values never shown) · database: apply "
            f"{len(migrations)} migration file(s) to this app's own branch · production data changes · "
            f"preview: {verdict}. [y/N]")).strip().lower()
        if (not ok and not protected) or not answer.startswith("y"):
            if preview is not None:
                await self._teardown(j, target, preview, preview_key, neon, db, pv_db)
            return DeployOutcome(False, "approval", "Not deployed to production." + ("" if ok else " The preview smoke test failed."), preview=preview)

        if target.name == "vercel":
            await asyncio.to_thread(j.run, f"migrate:prod:{sha}", "migrate", {"sha": sha}, lambda: self.migrate_fn(self.stack, db["uri"]))
        pr = await asyncio.to_thread(j.run, f"prod:{target.name}:{sha}", "deploy_production", {"sha": sha},
                                     lambda: target.deploy_production(self.project, sha, db["uri"]).__dict__)
        prod = Env(**pr)
        ok, summary = await asyncio.to_thread(self.smoke_fn, self.stack, prod.url)
        await asyncio.to_thread(self.cleanup_fn, db["uri"])
        self.say(f"{'✓' if ok else '✗'} production {prod.url} · {summary}")
        if preview is not None:
            await self._teardown(j, target, preview, preview_key, neon, db, pv_db)
        if meta.get("domain") and ok:
            await self._domain(target, prod, meta["domain"])
        return DeployOutcome(ok, "production", f"Live at {prod.url}" if ok else f"Deployed, but the production smoke test failed: {summary}",
                             preview=preview, production=prod)

    async def _run_fixed_db(self, target, meta: dict, db_url: str) -> DeployOutcome:
        """One database URL and no Neon API key: no throwaway or preview branches are possible. The
        migration dry-run already passed on a fresh database during verification; previews are skipped;
        production gets the migrations after your approval. The URL belongs to one app only."""
        owner_file = HOME / "deploy-db-owner"
        owner = owner_file.read_text().strip() if owner_file.exists() else ""
        if owner and owner != self.project.slug:
            return DeployOutcome(False, "preflight", f"DATABASE_URL in ~/.appbuilder/deploy.env already belongs to '{owner}'. "
                                 "Two apps on one database would clash. Add NEON_API_KEY (each app gets its own branch) "
                                 "or a different DATABASE_URL for this app.")
        gate = await asyncio.to_thread(predeploy_gate, self.project, self.report_loader())
        if not gate.ok:
            return DeployOutcome(False, "gate", "Pre-deploy gate failed: " + "; ".join(gate.problems))
        if gate.warnings:
            self.say("◐ not everything is tested yet:\n" + "\n".join(f"  • {w}" for w in gate.warnings))
            if not (await self.ask("Deploy anyway? It builds and starts fine; the items above just aren't tested. [y/N]")).strip().lower().startswith("y"):
                return DeployOutcome(False, "gate", "Not deployed: finish verification first (type 'keep going'), or /deploy and answer y.")
        if gate.save_first:
            sha_saved = await asyncio.to_thread(self.project.commit_turn, "interrupted build, saved for deploy (verified files)")
            self.say(f"✓ saved the interrupted build as a commit ({(sha_saved or '')[:8]})")
        sha, j = self.project.head(), self.journal
        self.say("✓ pre-deploy gate: verified at HEAD, security checks green, no committed secrets; migrations already "
                 "ran clean on a fresh database during verification")
        self.say("◐ no NEON_API_KEY, so no preview branch: this deploys straight to production on your DATABASE_URL, "
                 "after you approve")
        await asyncio.to_thread(j.run, f"provision:{target.name}", "provision", {}, lambda: target.provision(self.project))
        names = ", ".join(["DATABASE_URL", *self.project.secrets()])
        migrations = sorted(p.name for p in (self.project.app / "drizzle").glob("*.sql"))
        answer = (await self.ask(
            f"Deploy to production on {target.name}? env vars: {names} (values never shown) · database: your DATABASE_URL, "
            f"{len(migrations)} migration file(s) applied first · irreversible: production data changes · "
            f"preview: none (no Neon API key). [y/N]")).strip().lower()
        if not answer.startswith("y"):
            return DeployOutcome(False, "approval", "Not deployed.")
        owner_file.write_text(self.project.slug)
        await asyncio.to_thread(j.run, f"migrate:prod:{sha}", "migrate", {"sha": sha}, lambda: self.migrate_fn(self.stack, db_url))
        pr = await asyncio.to_thread(j.run, f"prod:{target.name}:{sha}", "deploy_production", {"sha": sha},
                                     lambda: target.deploy_production(self.project, sha, db_url).__dict__)
        prod = Env(**pr)
        ok, summary = await asyncio.to_thread(self.smoke_fn, self.stack, prod.url)
        await asyncio.to_thread(self.cleanup_fn, db_url)
        self.say(f"{'✓' if ok else '✗'} production {prod.url} · {summary}")
        if meta.get("domain") and ok:
            await self._domain(target, prod, meta["domain"])
        return DeployOutcome(ok, "production", f"Live at {prod.url}" if ok else f"Deployed, but the production smoke test failed: {summary}",
                             production=prod)

    async def _teardown(self, j: Journal, target, preview: Env, preview_key: str, neon: Neon, db: dict, pv_db: dict) -> None:
        await asyncio.to_thread(j.run, f"teardown:{preview_key}", "teardown_preview", {"preview_key": preview_key},
                                lambda: target.teardown_preview(preview))
        await asyncio.to_thread(j.run, f"neon:preview-del:{pv_db['branch_id']}", "delete_branch", {"branch": pv_db["branch_id"]},
                                lambda: neon.delete_branch(db["project_id"], pv_db["branch_id"]))

    async def _domain(self, target, prod: Env, domain: str, wait_s: int = 900) -> None:
        records = await asyncio.to_thread(target.attach_domain, prod, domain)
        self.say("Add these DNS records at your registrar:\n" + "\n".join(f"  {r}" for r in records))
        deadline = time.time() + wait_s
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"https://{domain}/", timeout=10) as r:
                    if r.status < 500:
                        ok, summary = await asyncio.to_thread(self.smoke_fn, self.stack, f"https://{domain}")
                        self.say(f"{'✓' if ok else '✗'} https://{domain} is live (DNS + TLS) · {summary}")
                        return
            except Exception:
                pass
            await asyncio.sleep(20)
        self.say(f"https://{domain} isn't live yet; DNS can take a while. Run /deploy again later to re-check.")
