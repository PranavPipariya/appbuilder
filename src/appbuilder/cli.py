"""`appbuilder` command line: new, resume, list."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from prompt_toolkit import PromptSession

from .config import MissingKey, Profile, Settings, load_openrouter_key
from .ui import Session, make_console, screen_profile
from .workspace import Project


async def _amain(args: argparse.Namespace) -> int:
    console = make_console()
    try:
        load_openrouter_key()
    except MissingKey as e:
        console.print(f"[#e06c75]{e}[/]")
        return 2
    settings = Settings.load()

    if args.cmd == "list":
        projects = Project.list()
        if not projects:
            console.print("[dim]No projects yet. Start one with: appbuilder new <name>[/]")
        for p in projects:
            console.print(f"  [bold]{p.slug}[/]  [dim]{p.meta.get('name')} · turn {p.meta.get('turn', 0)} · {p.root}[/]")
        return 0

    profile = Profile.load()
    if profile is None:
        profile = await screen_profile(PromptSession(), console)

    if args.cmd == "import":
        from .importer import baseline_specs, create_imported_project, infer_conventions
        from .explorer import explore
        from .ledger import Ledger
        from .stack import Stack
        from .trace import Tracer
        from pathlib import Path as _P
        try:
            project, compat = create_imported_project(_P(args.path).expanduser().resolve(), args.name)
        except ValueError as e:
            console.print(f"[#e06c75]{e}[/]")
            return 1
        console.print(f"compatibility: [bold]{compat.level}[/]" + "".join(f"\n  • {r}" for r in compat.reasons))
        stack, tracer, ledger = Stack(project), Tracer(harness_dir=project.harness, phase="import"), Ledger(project.harness / "intent")
        with console.status("starting the imported app…"):
            stack.up()
        conv = await infer_conventions(project, ledger, settings=settings, tracer=tracer)
        console.print(f"[dim]{len(conv.conventions)} conventions recorded as inferred ledger entries (/intent)[/]")
        with console.status("recording a behavior baseline before anything changes…"):
            ex = await explore(project, stack, ledger, settings=settings, tracer=tracer, max_probes=5, baseline=True)
        ids = baseline_specs(project, ex.probes)
        console.print(f"[#7fd88f]✓[/] baseline: {len(ids)} existing behavior(s) frozen as checks ({', '.join(ids) or 'none'}) · ${tracer.run_cost():.4f}")
    elif args.cmd == "resume":
        slug = args.name or (Project.list()[0].slug if Project.list() else None)
        if not slug:
            console.print("[dim]Nothing to resume. Start with: appbuilder new <name>[/]")
            return 1
        try:
            project = Project.open(slug)
        except FileNotFoundError as e:
            console.print(f"[#e06c75]{e}[/]")
            return 1
    elif args.cmd == "new":
        name = args.name or (await PromptSession().prompt_async("Project name › ")).strip() or "my-app"
        project = Project.create(name)

    await Session(project, settings, profile, console).start()
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("PROMPT_TOOLKIT_NO_CPR", "1")   # no "terminal doesn't support CPR" warning (F99)
    ap = argparse.ArgumentParser(prog="appbuilder", description="Build, verify and ship full-stack web apps from your terminal.")
    sub = ap.add_subparsers(dest="cmd")
    p_new = sub.add_parser("new", help="start a new project")
    p_new.add_argument("name", nargs="?")
    p_res = sub.add_parser("resume", help="resume a project (defaults to the most recent)")
    p_res.add_argument("name", nargs="?")
    sub.add_parser("list", help="list projects")
    p_imp = sub.add_parser("import", help="import an existing Next.js repo (compatibility check + behavior baseline first)")
    p_imp.add_argument("path")
    p_imp.add_argument("name", nargs="?")
    p_smoke = sub.add_parser("smoke", help="tiny app end to end on the cheapest models (tests the wiring; cents)")
    p_smoke.add_argument("--deploy", action="store_true", help="also /deploy it through Neon + Vercel")
    p_smoke.add_argument("--keep", action="store_true", help="keep the smoke project afterwards (default: removed)")
    args = ap.parse_args(argv)
    if args.cmd == "smoke":
        from .smoke import run as smoke_run
        return smoke_run(deploy=args.deploy, keep=args.keep)
    if args.cmd is None:
        args.cmd, args.name = ("resume", None) if Project.list() else ("new", None)
    try:
        return asyncio.run(_amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
