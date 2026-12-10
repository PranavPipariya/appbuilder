"""Plan mode in the terminal (brief §5.2, §8): questions one at a time with the recommended
answer marked, then the full plan card with editable assumptions, opt-in extras, design
directions and the reference expansion. Nothing is built until the user approves. Plan mode
never times out.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from rich.console import Group
from rich.markup import escape as E
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .intent import Answer, Candidate, PlanCard, Review

if TYPE_CHECKING:
    from .ui import Session

from .ui_live import ACCENT, block  # noqa: E402  (opencode palette)
LETTERS = "abcd"
REVIEW_HELP = ("[dim]approve to build · q1 b change a choice · x2 add an extra · d2 other design · -a3 drop an "
               "assumption · a3: <text> rewrite it · details full plan · cancel[/]")


class TerminalAnswerer:
    def __init__(self, session: "Session") -> None:
        self.s = session

    async def answer(self, c: Candidate, round_no: int) -> Answer:
        lines = [Text.from_markup(f"[bold]{E(c.question)}[/]")]
        for i, o in enumerate(c.options):
            rec = f"  [{ACCENT}]← recommended[/]" if i == c.recommended else ""
            lines.append(Text.from_markup(f"  [{ACCENT}]{LETTERS[i]}[/]  {E(o.label)}{rec}"))
        tag = "[#e06c75]irreversible[/]" if c.reversibility == "irreversible" else "[dim]reversible[/]"
        self.s.console.print(block(Group(*lines), title=f"{c.id} · {tag} · round {round_no}", title_align="left", border_style=ACCENT))
        raw = (await self.s.ask(f"{LETTERS[:len(c.options)]}, your own answer, or Enter for the recommended")).strip()
        if not raw:
            return Answer(c, option=c.recommended, you_decide=True)
        if len(raw) == 1 and raw.lower() in LETTERS[:len(c.options)]:
            return Answer(c, option=LETTERS.index(raw.lower()))
        if raw.lower() in ("you decide", "idk", "any", "whatever"):
            return Answer(c, you_decide=True)
        return Answer(c, free_text=raw)

    def render(self, card: PlanCard, review: Review, *, full: bool = False) -> Panel:
        """Compact by default (titles and picks, one line each); `details` shows every statement."""
        d = card.draft
        cut = (lambda t, n=72: t) if full else (lambda t, n=72: t if len(t) <= n else t[: n - 1].rstrip() + "…")
        parts: list = [Text.from_markup(f"[bold]{E(d.goal)}[/]")]
        if card.stated():
            t = Table(show_header=False, box=None, padding=(0, 1))
            for r in card.stated():
                t.add_row("[#7fd88f]•[/]", f"{E(r.title)}" + (f" [dim]— {E(r.statement)}[/]" if full else ""))
            parts += [Text.from_markup("\n[bold]What you'll get[/]"), t]
        if card.answers:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for a in card.answers:
                t.add_row("•", f"{E(a.candidate.topic)}: [bold]{E(a.label)}[/]" + (" [dim](my pick)[/]" if a.you_decide else ""))
            parts += [Text.from_markup("\n[bold]Your answers[/]"), t]
        if card.result.choices:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for i, c in enumerate(card.result.choices, 1):
                picked = review.choices.get(c.id, c.recommended)
                label = picked if isinstance(picked, str) else c.options[max(0, min(picked, len(c.options) - 1))].label
                others = " · ".join(f"{LETTERS[j]}) {E(cut(o.label, 34))}" for j, o in enumerate(c.options) if (isinstance(picked, str) or j != picked))
                t.add_row(f"[{ACCENT}]q{i}[/]", f"{E(c.topic)}: [bold]{E(cut(label, 48))}[/] [dim]— or {others}[/]")
            parts += [Text.from_markup("\n[bold]Decided for you[/] [dim](change with q<n> <letter>)[/]"), t]
        assumptions = card.assumptions()
        if assumptions and full:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for i, a in enumerate(assumptions, 1):
                text = review.edited_assumptions.get(i - 1, a.statement)
                style = "strike dim" if (i - 1) in review.rejected_assumptions else ""
                t.add_row(f"[{ACCENT}]a{i}[/]", Text.from_markup(f"{E(a.title)} [dim]— {E(text)}[/]" + ("  [#e06c75](rejected)[/]" if style else ""), style=style))
            parts += [Text.from_markup("\n[bold]Assumed[/] [dim](edit or reject any)[/]"), t]
        elif assumptions:
            line = Text("")
            for i, a in enumerate(assumptions, 1):
                rejected = (i - 1) in review.rejected_assumptions
                if i > 1:
                    line.append("  ·  ", style="#3c3c3c")
                line.append(f"a{i} ", style=ACCENT)
                line.append(a.title, style="strike #808080" if rejected else "")
            parts += [Text.from_markup("\n[bold]Assumed[/] [dim](-a<n> to drop one · details to read them)[/]"), line]
        extras = card.extras()
        if extras:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for i, x in enumerate(extras, 1):
                mark = "[#7fd88f]✓[/]" if (i - 1) in review.extras else "○"
                t.add_row(f"[{ACCENT}]x{i}[/]", f"{mark} {E(x.title)}" + (f" [dim]— {E(x.why)}[/]" if full else ""))
            parts += [Text.from_markup("\n[bold]Optional extras[/] [dim](nothing extra is built unless you pick it: x<n>)[/]"), t]
        if d.reference:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for i, f in enumerate(d.reference.core, 1):
                mark = "○" if (i - 1) in review.reference_core_dropped else "[#7fd88f]✓[/]"
                t.add_row(f"[{ACCENT}]c{i}[/]", f"{mark} {E(f)}")
            for i, f in enumerate(d.reference.stretch, 1):
                mark = "[#7fd88f]✓[/]" if (i - 1) in review.reference_stretch_added else "○"
                t.add_row(f"[{ACCENT}]s{i}[/]", f"{mark} [dim]{E(f)}[/]")
            parts += [Text.from_markup(f"\n[bold]Like {E(d.reference.reference)}[/] [dim](core ticked, stretch not)[/]"), t]
        if d.design_directions:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for i, dd in enumerate(d.design_directions, 1):
                mark = f"[{ACCENT}]●[/]" if (i - 1) == review.design else "○"
                detail = f"{dd.description}; {dd.palette}; {dd.type_hint}" if full else dd.description
                t.add_row(f"[{ACCENT}]d{i}[/]", f"{mark} [bold]{E(dd.name)}[/] [dim]— {E(cut(detail, 70))}[/]")
            parts += [Text.from_markup("\n[bold]Design direction[/]"), t]
        if card.fixes:
            t = Table(show_header=False, box=None, padding=(0, 1))
            for f in card.fixes:
                if f.action == "note":
                    t.add_row("[#f5a742]![/]", f"[dim]{E(f.because)}[/]")
                    continue
                what = "dropped" if f.action == "drop" else f"now: {E(cut(f.statement, 80))}"
                t.add_row("[#7fd88f]✓[/]", f"[bold]{E(f.target)}[/] {what} [dim]— {E(cut(f.because, 90))}[/]")
            parts += [Text.from_markup("\n[bold]Made consistent[/] [dim](your answers win over my assumptions)[/]"), t]
        missing = [k for k in d.required_keys if k.env_var not in review.keys_provided]
        if missing:
            parts.append(Text.from_markup("\n[bold]Deferred[/] [dim](stubbed honestly until a key is provided)[/]\n" +
                                          "\n".join(f"  • {E(k.feature)}: no {E(k.env_var)} ({E(k.provider)})" for k in missing)))
        routes = E(", ".join(r.path for r in d.contract.routes))
        parts.append(Text.from_markup(f"\n[bold]Pages[/] [dim]{routes}[/]"))
        return block(Group(*parts), title="Your plan · nothing is built until you approve", title_align="left", border_style=ACCENT)

    async def review(self, card: PlanCard) -> Review:
        review = Review(approved=False)
        for k in card.draft.required_keys:
            ans = (await self.s.ask(f"{k.feature} needs {k.env_var} ({k.provider}). Paste a test key, or Enter to defer it")).strip()
            if ans:
                self.s.provide_app_secret(k.env_var, ans)
                review.keys_provided.add(k.env_var)
        n_assume, n_extra = len(card.assumptions()), len(card.extras())
        ref = card.draft.reference
        full = False
        while True:
            self.s.console.print(self.render(card, review, full=full))
            self.s.console.print(Text.from_markup(REVIEW_HELP))
            raw = (await self.s.ask("approve, or change something")).strip()
            low = raw.lower()
            full = low in ("details", "detail", "more", "full")
            if full:
                continue
            if low in ("approve", "approved", "ok", "okay", "yes", "y", "go", "lgtm", "looks good", "sounds good", "build", "build it", "ship it"):
                review.approved = True
                return review
            if low in ("cancel", "stop", "no", "n", "quit"):
                return review
            if m := re.fullmatch(r"q\s*(\d+)\s+(.+)", raw, flags=re.I) or re.fullmatch(r"q(\d+)([a-d])", raw, flags=re.I):
                i = int(m[1]) - 1
                if 0 <= i < len(card.result.choices):
                    c = card.result.choices[i]
                    v = m[2].strip()
                    review.choices[c.id] = LETTERS.index(v.lower()) if len(v) == 1 and v.lower() in LETTERS[:len(c.options)] else v
                continue
            if m := re.fullmatch(r"x\s*(\d+)", low):
                i = int(m[1]) - 1
                if 0 <= i < n_extra:
                    review.extras ^= {i}
                continue
            if m := re.fullmatch(r"d\s*(\d+)", low):
                i = int(m[1]) - 1
                if 0 <= i < len(card.draft.design_directions):
                    review.design = i
                continue
            if m := re.fullmatch(r"([-+])\s*a\s*(\d+)", low):
                i = int(m[2]) - 1
                if 0 <= i < n_assume:
                    (review.rejected_assumptions.add if m[1] == "-" else review.rejected_assumptions.discard)(i)
                continue
            if m := re.fullmatch(r"a\s*(\d+)\s*:\s*(.+)", raw, flags=re.I):
                i = int(m[1]) - 1
                if 0 <= i < n_assume:
                    review.edited_assumptions[i] = m[2].strip()
                    review.rejected_assumptions.discard(i)
                continue
            if ref and (m := re.fullmatch(r"-\s*c\s*(\d+)", low)) and 0 < int(m[1]) <= len(ref.core):
                review.reference_core_dropped ^= {int(m[1]) - 1}
                continue
            if ref and (m := re.fullmatch(r"\+\s*s\s*(\d+)", low)) and 0 < int(m[1]) <= len(ref.stretch):
                review.reference_stretch_added ^= {int(m[1]) - 1}
                continue
            self.s.console.print("[dim]Didn't catch that — type 'approve' to build, 'cancel' to stop, 'details', or e.g. 'x1', 'd2', 'q1 b'.[/]")
