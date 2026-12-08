"""Render every screen of the terminal flow from sample data, to look at the design without a build.

    uv run python scripts/ui_preview.py [out_dir]     → one SVG per screen + all.svg
"""

import io
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.rule import Rule
from rich.text import Text

from appbuilder.intent import Assumption, Candidate, ContractRoute, DesignDirection, Extra, IntentDraft, IntentResult, Option, PlanCard, Requirement, Review, UIContract
from appbuilder.plancard import TerminalAnswerer
from appbuilder.ui_live import ACCENT, LiveState, Story, finish_card, render_panel, welcome_card

out = Path(sys.argv[1] if len(sys.argv) > 1 else "ui-preview")
out.mkdir(parents=True, exist_ok=True)
W = 110


def shot(name: str, draw) -> Console:
    c = Console(record=True, width=W, force_terminal=True, color_system="truecolor", file=io.StringIO())
    draw(c)
    c.save_svg(str(out / f"{name}.svg"), title=f"appbuilder · {name}")
    return c


def prompt(c, text=""):
    c.print(Text.assemble(("› ", f"bold {ACCENT}"), (text, "")))


def panel(st, **kw):
    base = dict(project="reading-list", cost_turn=0.084, cost_project=0.31, ledger_summary="17 approved", checks_summary=None, preview=None, width=W)
    base.update(kw)
    return render_panel(st, **base)


# 1. welcome
shot("1-welcome", lambda c: (c.print(welcome_card("reading-list", preview="http://localhost:3000", ledger_summary="empty", resumed=False, health="boot ok · 3 pages · 0 console errors")),
                            prompt(c), c.print(panel(LiveState(), ledger_summary="nothing planned yet", cost_project=0.0, preview="localhost:3000"))))

# 2. plan mode thinking → finding decisions
st = LiveState(); st.begin("plan"); st.enter("plan"); st.started = st.step_started = time.time() - 9
st.who, st.activity, st.detail, st.tokens = "Planner", "is thinking it through", "“…who adds books — just me, or shared with friends? and what does finished mean…”", 812
def plan_thinking(c):
    prompt(c, "a reading list where I track books I want to read, am reading, or have finished")
    c.print(); c.print(Text.from_markup(f"[bold {ACCENT}]◆ Planning[/]"))
    c.print(); prompt(c); c.print(panel(st))
shot("2-plan-thinking", plan_thinking)
st2 = LiveState(); st2.begin("plan"); st2.enter("plan"); st2.started = st2.step_started = time.time() - 24
st2.who, st2.activity, st2.tokens = "Planner", "is mapping out your app", 2471
st2.found = ["who can see the list", "what statuses mean", "duplicate books", "sorting within a status"]
shot("3-plan-finding", lambda c: (prompt(c), c.print(panel(st2))))

# 3. a question + the plan card
q = Candidate(id="Q1", topic="who can see a reading list", question="Is your reading list private, or can others see it?",
              options=[Option(label="Private — only you see your books", implies=["B never sees A's books"]),
                       Option(label="Shareable — a public link shows your list read-only", implies=["anyone with the link sees it"])],
              recommended=0, reversibility="irreversible", category="privacy")
ch = Candidate(id="Q2", topic="order within a status", question="How are books ordered?", options=[Option(label="Newest first", implies=["newest on top"]), Option(label="Title A–Z", implies=["alphabetical"])],
               recommended=0, reversibility="reversible", category="behavior")
draft = IntentDraft(goal="A private reading list that tracks books across three statuses",
                    stated=[Requirement(title="Track books", statement="Add a book with title and author; it appears under its status"),
                            Requirement(title="Three statuses", statement="Want to read, reading, finished; change status in one click")],
                    candidates=[q, ch], assumptions=[Assumption(title="Persistence", statement="Books survive reloads and new sessions"),
                                                     Assumption(title="Empty states", statement="An empty status section says how to add a book")],
                    extras=[Extra(title="Reading goals", statement="A yearly book goal with progress", why="keeps you motivated"),
                            Extra(title="Cover images", statement="Fetch covers by title", why="makes the list feel alive")],
                    design_directions=[DesignDirection(name="Library calm", description="cream paper, serif headings", palette="cream, burgundy", type_hint="Source Serif"),
                                       DesignDirection(name="Clean shelf", description="white cards, tight grid", palette="white, slate, one blue", type_hint="Inter")],
                    contract=UIContract(routes=[ContractRoute(path="/", purpose="list"), ContractRoute(path="/books/new", purpose="add")], elements=[]))
res = IntentResult(draft=draft, judgments={}, rounds=[[q]], folded=[], choices=[ch])
class S:
    console = Console(file=io.StringIO())
ta = TerminalAnswerer(S())
def plan_card(c):
    line = Text("  "); line.append("4 decisions found", style="bold")
    line.append("  ·  1 needs your answer  ·  1 choice I made  ·  2 assumptions  ·  2 optional extras", style="dim")
    c.print(line); c.print()
    from appbuilder.ui_live import block as Panel
    from rich.console import Group
    c.print(Panel(Group(Text("Is your reading list private, or can others see it?", style="bold"),
                        Text.from_markup(f"  [{ACCENT}]a[/]  Private — only you see your books  [{ACCENT}]← recommended[/]"),
                        Text.from_markup(f"  [{ACCENT}]b[/]  Shareable — a public link shows your list read-only")),
                  title="Q1 · [#e06c75]irreversible[/] · round 1", title_align="left", border_style=ACCENT))
    c.print(Text.from_markup(f"[bold {ACCENT}]?[/] a, b, your own answer, or Enter for the recommended"))
    prompt(c, ""); c.print()
    c.print(ta.render(PlanCard(result=res, answers=[]), Review(approved=False, extras={0})))
shot("4-plan-card", plan_card)

# 4. mid-build: the story + the live panel
bt = LiveState(); bt.begin("build"); bt.started = time.time() - 252
c_story = Console(record=True, width=W, force_terminal=True, color_system="truecolor", file=io.StringIO())
story = Story(c_story, bt, verbose=lambda: False)
for ev in [
    {"type": "model_start", "role": "verifier_author"},
    {"type": "tool_call", "role": "verifier_author", "tool": "write_file", "status": "success", "args": {"file_path": "/acceptance/app.spec.ts"}, "result_head": "Updated"},
    {"type": "model_start", "role": "builder"},
    *[{"type": "tool_call", "role": "builder", "tool": t, "status": "success", "args": {"file_path": f}, "result_head": "Updated file typecheck: clean"}
      for t, f in [("write_file", "/app/src/db/schema.ts"), ("write_file", "/app/src/server/books.ts"), ("write_file", "/app/src/app/page.tsx"),
                   ("write_file", "/app/src/app/books/new/page.tsx"), ("write_file", "/app/src/app/api/books/route.ts"), ("edit_file", "/app/src/app/layout.tsx")]],
    {"type": "tool_call", "role": "builder", "tool": "execute", "status": "success", "args": {"command": "pnpm db:generate --name books"}, "result_head": "[exit 0]"},
    {"type": "tool_call", "role": "builder", "tool": "execute", "status": "success", "args": {"command": "pnpm db:migrate"}, "result_head": "[exit 0]"},
    {"type": "tool_start", "role": "builder", "tool": "write_file", "args": {"file_path": "/app/src/app/books/[id]/page.tsx"}},
]:
    story.on_event(ev)
story.flush()
def mid_build(c):
    for line in c_story.export_text(styles=True).splitlines():
        c.print(Text.from_ansi(line))
    c.print(); prompt(c); c.print(panel(bt))
shot("5-building", mid_build)

# 5. verification ticking off
vt = bt
c_v = Console(record=True, width=W, force_terminal=True, color_system="truecolor", file=io.StringIO())
sv = Story(c_v, vt, verbose=lambda: False)
sv.section("verify")
for layer, status, note in [("typecheck", "ok", ""), ("lint", "ok", ""), ("migrations", "ok", ""), ("build", "ok", ""), ("boot", "ok", "6 pages"),
                            ("runtime", "ok", ""), ("e2e", "run", "")]:
    sv.verify_layer(layer, status, note)
vt.files_written = {f"f{i}" for i in range(9)}; vt.files_edited = {"layout.tsx", "page.tsx"}; vt.commands = 6
def verifying(c):
    for line in c_v.export_text(styles=True).splitlines():
        c.print(Text.from_ansi(line))
    c.print(); prompt(c); c.print(panel(vt))
shot("6-verifying", verifying)

# 6. finish
rows = [("I-01", "Create a game room", "proven", ""), ("I-02", "Share the room with a friend", "proven", ""),
        ("I-03", "Take turns placing X and O", "proven", ""), ("I-04", "Three in a row wins", "failing", "EXPECTATION: both players see 'X wins'"),
        ("I-05", "Rematch in the same room", "untested", ""), ("I-06", "Leaderboard", "later", "")]
from appbuilder.ui_live import plan_line
shot("6b-plan-line", lambda c: c.print(plan_line(rows)))
shot("7-finished", lambda c: (c.print(finish_card(ok=False, preview="http://localhost:3000", checks=(9, 11), files=11, seconds=611, cost=0.214, plan_rows=rows)),
                             prompt(c), c.print(panel(LiveState(), checks_summary="checks 17/17 ✓", preview="localhost:3000", ledger_summary="17 done"))))
print("rendered to", out)
