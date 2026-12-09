"""Decision report after each turn (brief §5.9).

An isolated reviewer that has NOT seen the builder's summary reads the turn's git diff, the
ledger, the user's request and any scope expansions, and lists unrequested changes (each
revertable), deferred or stubbed work, and implementation decisions with the alternatives that
were rejected. Reasonable unrequested changes become `inferred` ledger entries for the user to
acknowledge. Reports are saved under .harness/decisions/.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field
from rich.markup import escape as E
from rich.panel import Panel
from .ui_live import block
from rich.table import Table

from .config import Settings
from .ledger import Category, Ledger
from .models import role_stack
from .trace import Tracer
from .workspace import Project


class UnrequestedChange(BaseModel):
    summary: str
    files: list[str] = Field(description="Repo-relative paths (from the diff) that make up this change")
    reasonable: bool = Field(description="True if a careful builder would plausibly make it (e.g. a needed helper), False if it's scope creep or an unasked behavior change")
    category: Category = "feature"


class Stub(BaseModel):
    what: str
    where: str
    ledger_id: str | None = None


class Decision(BaseModel):
    decision: str = Field(description="What was left unspecified, e.g. 'how streaks are stored'")
    chosen: str
    alternatives: list[str] = Field(description="Alternatives that were rejected")
    why: str


class DecisionReport(BaseModel):
    unrequested: list[UnrequestedChange] = Field(default_factory=list)
    stubs: list[Stub] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)


REVIEW_PROMPT = """You are an independent reviewer in an app builder. You did NOT write this code and
you have not seen the builder's own summary. Compare the turn's diff against the user's request and
the approved intent ledger, and report:
1. unrequested: every change that neither the request nor an approved/done ledger entry asked for
   (new behavior, removed behavior, changed copy/visuals, new dependencies). Group by change; list
   the files; say whether it's reasonable (a needed helper, a migration for an approved model) or
   creep. Removing TEMPLATE EXAMPLE scaffolding is expected, not unrequested.
2. stubs: anything deferred, mocked, faked or left TODO, and where.
3. decisions: implementation choices the ledger didn't specify (data shapes, libraries, rules,
   edge-case behavior), with the alternatives that were rejected and why.
Be specific and short. Don't praise."""

MAX_DIFF = 60_000


def turn_diff(project: Project, base: str, head: str = "HEAD") -> str:
    stat = project.git("diff", "--stat", base, head)
    full = project.git("diff", "--unified=2", base, head, "--", ".", ":(exclude)pnpm-lock.yaml", ":(exclude)drizzle/meta/**")
    if len(full) > MAX_DIFF:
        full = full[:MAX_DIFF] + f"\n… diff truncated ({len(full)} chars total; see git)"
    return f"{stat}\n\n{full}"


@dataclass
class ReviewOutcome:
    report: DecisionReport
    path: Path
    inferred_ids: list[str]


async def review_turn(project: Project, ledger: Ledger, *, request: str, base: str, turn: int, settings: Settings,
                      tracer: Tracer, expansions: list[dict] | None = None, model: BaseChatModel | None = None) -> ReviewOutcome | None:
    if project.head() == base:
        return None
    payload = {"request": request, "ledger": ledger.render(include_rejected=True),
               "scope_expansions": expansions or [], "diff": turn_diff(project, base)}
    m, mw = role_stack("reviewer", settings, tracer, model_override=model)
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=REVIEW_PROMPT, response_format=ToolStrategy(DecisionReport))
    report: DecisionReport | None = (await agent.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload)}]})).get("structured_response")
    if report is None:   # the model call failed (e.g. no credit): no report this turn rather than a crash
        return None
    inferred: list[str] = []
    for u in report.unrequested:
        if u.reasonable:
            inferred.append(ledger.propose(title=u.summary[:80], statement=f"{u.summary} (files: {', '.join(u.files[:5])})",
                                           source="inferred", category=u.category, confidence=0.6, by="reviewer"))
    out = project.harness / "decisions" / f"turn-{turn:03d}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"turn": turn, "base": base, "head": project.head(), "request": request,
                               "expansions": expansions or [], "inferred_ids": inferred, **report.model_dump()}, indent=2))
    tracer.write({"type": "decision_report", "role": "reviewer", "turn": turn, "unrequested": len(report.unrequested),
                  "unrequested_files": sum(len(u.files) for u in report.unrequested), "stubs": len(report.stubs),
                  "decisions": len(report.decisions), "expansions": len(expansions or [])})
    return ReviewOutcome(report=report, path=out, inferred_ids=inferred)


def latest_report(project: Project) -> dict | None:
    files = sorted((project.harness / "decisions").glob("turn-*.json"))
    return json.loads(files[-1].read_text()) if files else None


def render_report(data: dict, *, top: int | None = 3) -> Panel:
    t = Table(show_header=False, box=None, padding=(0, 1))
    un = data.get("unrequested", [])
    for i, u in enumerate(un[:top] if top else un, 1):
        tag = "[dim]reasonable[/]" if u["reasonable"] else "[#f5a742]creep[/]"
        t.add_row(f"[#8B5CF6]u{i}[/]", f"{E(u['summary'])} {tag} [dim]({E(', '.join(u['files'][:3]))}) · /revert {i}[/]")
    for s in (data.get("stubs", [])[:top] if top else data.get("stubs", [])):
        t.add_row("[#f5a742]stub[/]", f"{E(s['what'])} [dim]— {E(s['where'])}[/]")
    for d in (data.get("decisions", [])[:top] if top else data.get("decisions", [])):
        alts = ", ".join(d["alternatives"][:3])
        t.add_row("[dim]chose[/]", f"{E(d['decision'])}: [bold]{E(d['chosen'])}[/] [dim](not {E(alts)})[/]")
    for e in data.get("expansions", []):
        t.add_row("[#f5a742]scope+[/]", f"{E(', '.join(e['paths']))} [dim]— {E(e['reason'])}[/]")
    more = ""
    if top:
        hidden = max(0, len(un) - top) + max(0, len(data.get("stubs", [])) - top) + max(0, len(data.get("decisions", [])) - top)
        more = f" · {hidden} more in /decisions" if hidden else ""
    title = f"decision report · turn {data.get('turn')} · {len(un)} unrequested{more}"
    return block(t if t.row_count else "[dim]Nothing unrequested, stubbed or undecided.[/]", title=title, title_align="left", border_style="#fab283")


def revert_change(project: Project, data: dict, index: int) -> str:
    """Revert the files of unrequested change #index to the turn's base, as a new commit."""
    un = data.get("unrequested", [])
    if not 1 <= index <= len(un):
        return f"No unrequested change #{index}."
    files = un[index - 1]["files"]
    base = data["base"]
    restored, removed = [], []
    for f in files:
        exists_at_base = project.git("cat-file", "-e", f"{base}:{f}", check=False) == "" and \
            project.git("ls-tree", "--name-only", base, f, check=False).strip() == f
        if exists_at_base:
            project.git("checkout", base, "--", f)
            restored.append(f)
        elif (project.app / f).exists():
            (project.app / f).unlink()
            removed.append(f)
    sha = project.commit_turn(f"revert unrequested change: {un[index - 1]['summary'][:60]}")
    return f"Reverted {len(restored)} file(s), removed {len(removed)} new file(s)" + (f" · commit {sha[:8]}" if sha else " · nothing to change")
