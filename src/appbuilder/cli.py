"""`appbuilder` command line: new, resume, list."""

from __future__ import annotations

import argparse
import asyncio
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
        console.print(f"[red]{e}[/]")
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

    if args.cmd == "resume":
        slug = args.name or (Project.list()[0].slug if Project.list() else None)
        if not slug:
            console.print("[dim]Nothing to resume. Start with: appbuilder new <name>[/]")
            return 1
        project = Project.open(slug)
    else:
        name = args.name or (await PromptSession().prompt_async("Project name › ")).strip() or "my-app"
        project = Project.create(name)

    await Session(project, settings, profile, console).start()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="appbuilder", description="Build, verify and ship full-stack web apps from your terminal.")
    sub = ap.add_subparsers(dest="cmd")
    p_new = sub.add_parser("new", help="start a new project")
    p_new.add_argument("name", nargs="?")
    p_res = sub.add_parser("resume", help="resume a project (defaults to the most recent)")
    p_res.add_argument("name", nargs="?")
    sub.add_parser("list", help="list projects")
    args = ap.parse_args(argv)
    if args.cmd is None:
        args.cmd, args.name = ("resume", None) if Project.list() else ("new", None)
    try:
        return asyncio.run(_amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
