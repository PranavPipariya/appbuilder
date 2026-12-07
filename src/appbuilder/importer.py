"""Importing an existing repo (brief §5.11, Phase 10).

1. Compatibility check against the supported stack (Next.js App Router + TypeScript; Postgres).
2. Behavior baseline BEFORE anything is touched: the explorer runs in baseline mode and every
   probe that passes twice becomes a `BL-NN` regression check, so "preserve existing behavior"
   is something the gate can check (Replit's guide warns agents tend to rewrite imports).
3. The codebase's conventions are inferred into the ledger as `inferred` entries and into the
   project memory.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from .checks import record_hashes
from .config import PROJECTS_ROOT, TEMPLATE_DIR, Settings, clean_env, write_json
from .ledger import Category, Ledger
from .models import role_stack
from .trace import Tracer
from .workspace import Project, slugify, _free_port
import secrets as _secrets

IGNORE = shutil.ignore_patterns("node_modules", ".next", ".turbo", "dist", "build", ".vercel", ".env", ".env.*")


@dataclass
class Compatibility:
    level: Literal["supported", "partial", "unsupported"]
    reasons: list[str] = field(default_factory=list)
    package_manager: str = "pnpm"
    dev_command: str = ""
    migrate_command: str | None = None


def check_compatibility(repo: Path) -> Compatibility:
    reasons: list[str] = []
    pkg_path = repo / "package.json"
    if not pkg_path.exists():
        return Compatibility("unsupported", ["no package.json: not a Node.js web app"])
    pkg = json.loads(pkg_path.read_text())
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    if "next" not in deps:
        return Compatibility("unsupported", ["not a Next.js app (the harness verifies Next.js App Router apps)"])
    major = int(re.sub(r"[^0-9.]", "", deps["next"]).split(".")[0] or 0)
    app_dir = repo / "src" / "app" if (repo / "src" / "app").is_dir() else repo / "app"
    level: Literal["supported", "partial", "unsupported"] = "supported"
    if not app_dir.is_dir():
        return Compatibility("unsupported", ["no App Router directory (app/ or src/app/); Pages Router isn't supported"])
    if major < 15:
        level = "partial"; reasons.append(f"Next.js {major}: older than the harness's Next.js 16 conventions; checks still run")
    if "typescript" not in deps:
        level = "partial"; reasons.append("no TypeScript: the static layer's typecheck is skipped")
    pm = "pnpm" if (repo / "pnpm-lock.yaml").exists() else "yarn" if (repo / "yarn.lock").exists() else "npm"
    migrate = None
    if "drizzle-kit" in deps:
        migrate = f"{pm} exec drizzle-kit migrate"
    elif "prisma" in deps:
        level = "partial"; migrate = f"{pm} exec prisma migrate deploy"
        reasons.append("Prisma instead of Drizzle: migrations run with the repo's own tool; schema checks are more limited")
    elif "pg" not in deps and "postgres" not in deps and "@neondatabase/serverless" not in deps:
        reasons.append("no Postgres client found: data round-trip checks will be skipped unless one is added")
    if "better-auth" not in deps:
        reasons.append("auth isn't Better Auth: sign-up helpers in checks may need the repo's own selectors")
    install = {"pnpm": "pnpm install", "yarn": "corepack yarn install", "npm": "npm install"}[pm]
    dev = f"{install} && " + (f"{migrate} && " if migrate else "") + f"{pm} exec next dev -H 0.0.0.0 -p 3000"
    return Compatibility(level, reasons, package_manager=pm, dev_command=dev, migrate_command=migrate)


def create_imported_project(repo: Path, name: str | None = None, root: Path | None = None) -> tuple[Project, Compatibility]:
    compat = check_compatibility(repo)
    if compat.level == "unsupported":
        raise ValueError("Can't import: " + "; ".join(compat.reasons))
    base = root or PROJECTS_ROOT
    slug, n = slugify(name or repo.name), 1
    while (base / slug).exists():
        n += 1; slug = f"{slugify(name or repo.name)}-{n}"
    proj = Project(base / slug)
    proj.harness.mkdir(parents=True)
    for d in ("intent", "acceptance", "hidden", "runs", "decisions", "evidence", "memory"):
        (proj.harness / d).mkdir()
    shutil.copytree(repo, proj.app, ignore=IGNORE)
    if (proj.app / ".git").exists():
        shutil.rmtree(proj.app / ".git")  # the harness owns one commit per turn; the original repo stays untouched
    shutil.copy(TEMPLATE_DIR / "compose.yaml", proj.root / "compose.yaml")
    (proj.harness / "secrets.env").write_text(f"BETTER_AUTH_SECRET={_secrets.token_hex(32)}\n")
    (proj.harness / "secrets.env").chmod(0o600)
    write_json(proj.harness / "project.json", {"name": name or repo.name, "slug": slug, "port": _free_port(), "turn": 0,
                                                "imported_from": str(repo), "compatibility": compat.__dict__,
                                                "web_command": compat.dev_command})
    proj.git("init", "-q", "-b", "main"); proj.git("add", "-A"); proj.git("commit", "-q", "-m", "imported (unchanged)")
    return proj, compat


class Convention(BaseModel):
    title: str
    statement: str = Field(description="A rule the existing code follows, e.g. 'Server data access lives in src/server/*.ts and takes the user id from the session'")
    category: Category = "constraint"


class Conventions(BaseModel):
    conventions: list[Convention]
    summary: str = Field(description="One paragraph describing what the app does, for the explorer")


CONV_PROMPT = """You read an existing Next.js codebase that is being imported into an app builder. List
the conventions the code already follows that a careful contributor must keep (folder layout, data
access pattern, auth/session handling, validation, styling system, naming, testing), each as a short
testable rule, and summarize what the app does in one paragraph. Only state what the files show."""


async def infer_conventions(project: Project, ledger: Ledger, *, settings: Settings, tracer: Tracer,
                            model: BaseChatModel | None = None) -> Conventions:
    files = project.git("ls-files").splitlines()
    picked = [f for f in files if re.search(r"(package\.json|schema\.ts|auth\.ts|session\.ts|layout\.tsx|page\.tsx|route\.ts|next\.config\.\w+|tailwind|drizzle\.config)", f)][:25]
    payload = {"files": files[:400], "contents": {f: (project.app / f).read_text(errors="ignore")[:3000] for f in picked}}
    m, mw = role_stack("intent", settings, tracer, model_override=model)
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=CONV_PROMPT, response_format=ToolStrategy(Conventions))
    out: Conventions = (await agent.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload)}]}))["structured_response"]
    for c in out.conventions:
        ledger.propose(title=c.title[:80], statement=c.statement, source="inferred", category=c.category, confidence=0.7, by="intent")
    mem = project.harness / "memory" / "AGENTS.md"
    mem.write_text((mem.read_text() if mem.exists() else "# Project memory\n") +
                   "\n\n## Imported repo conventions (keep them)\n" + "\n".join(f"- {c.statement}" for c in out.conventions) + "\n")
    contract = project.harness / "acceptance" / "contract.json"
    if not contract.exists():
        contract.write_text(json.dumps({"goal": out.summary, "routes": [], "elements": [], "seed_users": []}, indent=2))
    return out


def baseline_specs(project: Project, probes: list[dict]) -> list[str]:
    """Probes that PASSED twice describe current behavior: freeze them as BL-NN regression checks."""
    from .explorer import _signup_ts
    out_dir = project.harness / "acceptance" / "baseline"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for pr in probes:
        runs = pr.get("runs") or []
        if len(runs) < 2 or any(r.get("__error") or r.get("__console_errors") for r in runs):
            continue
        n = len(written) + 1
        cid = f"BL-{n:02d}"
        title = re.sub(r"[`\\\"]", "", pr["title"])[:100]
        (out_dir / f"{cid.lower()}.spec.ts").write_text(
            f"// Behavior baseline recorded at import, before any change. Must keep passing.\n"
            f"import {{ test }} from \"@playwright/test\";\n{_signup_ts()}\n"
            f"test(\"[{cid}] existing behavior: {title}\", async ({{ page, context, browser }}) => {{\n"
            f"  const expectTrue = (cond: unknown, msg: string) => {{ if (!cond) throw new Error(\"EXPECTATION: \" + msg); }};\n"
            f"  {pr['body']}\n}});\n")
        written.append(cid)
    if written:
        record_hashes(project.harness)
    return written
