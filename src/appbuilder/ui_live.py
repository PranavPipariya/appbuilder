"""The live, app-like layer of the terminal UI.

Two surfaces, one state:
- The live panel, pinned above the input and redrawn in place: a step tracker
  (Plan → Checks → Build → Verify → Review), what is happening right now in plain words with a
  spinner, and a metrics row. During planning it streams the decisions as they're found.
- The story in scrollback: a section header per step, grouped summaries ("wrote 6 files ·
  typecheck clean"), command results only when they matter, and the orchestrator's messages as chat.
  `/verbose` brings back the raw per-tool events.

Everything is driven by tracer events (which cover every agent and subagent) plus explicit
progress calls from the planner and the verification runner. Rendering uses Rich; the panel is
handed to prompt_toolkit as ANSI.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Callable

from rich.console import Console, Group
from rich.markup import escape as E
from rich.box import Box
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

# ------------------------------------------------------------------ design tokens

# The palette is opencode's default dark theme (sst/opencode, packages/tui/src/theme/assets/opencode.json).
ACCENT = "#fab283"        # primary: peach
ACCENT_SOFT = "#5c9cf5"   # secondary: blue (links, file activity)
INFO = "#56b6c2"
OK = "#7fd88f"
WARN = "#f5a742"
BAD = "#e06c75"
TEXT = "#eeeeee"
MUTED = "#808080"
FAINT = "#3c3c3c"         # borderSubtle
BORDER = "#484848"
PANEL = "#141414"         # backgroundPanel
ELEMENT = "#1e1e1e"       # backgroundElement
INK = "#0a0a0a"           # background; text on a chip
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# opencode draws blocks as a thick left bar over a raised background, no box.
BAR = Box("┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n")
_NAMED = {"dim": BORDER, "yellow": WARN, "red": BAD, "green": OK, "#8B5CF6": ACCENT, "blue": ACCENT_SOFT}


def block(body="", title=None, title_align=None, border_style=None, subtitle=None, padding=(0, 2), **_) -> Panel:
    """A drop-in for Panel(...) in opencode's style: left bar in the block's colour, raised background,
    the title as a muted first line."""
    color = _NAMED.get(border_style or "", border_style) or ACCENT
    parts: list = []
    if title:
        t = title if isinstance(title, Text) else Text.from_markup(str(title))
        t.stylize_before(f"bold {color}", 0, len(t))
        parts += [t]
    if isinstance(body, str):
        body = Text.from_markup(body)
    parts.append(body)
    if subtitle:
        parts.append(Text.from_markup(str(subtitle), style=MUTED))
    return Panel(Group(*parts), box=BAR, border_style=color, style=f"on {PANEL}", padding=padding, expand=True)


def chip(label: str, color: str = ACCENT) -> Text:
    return Text(f" {label} ", style=f"bold {INK} on {color}")

STEPS = [("plan", "Plan"), ("checks", "Checks"), ("build", "Build"), ("verify", "Verify"), ("review", "Review")]
ROLE_STEP = {"intent": "plan", "verifier_author": "checks", "builder": "build", "verifier": "verify", "reviewer": "review",
             "explorer": "review", "judge": "review"}
ROLE_NAME = {"intent": "Planner", "verifier_author": "Check writer", "builder": "Builder", "verifier": "Verifier",
             "reviewer": "Reviewer", "explorer": "Explorer", "judge": "Visual check", "orchestrator": "Coordinator"}
SECTION = {"plan": "Planning", "checks": "Writing the checks first", "build": "Building your app",
           "verify": "Final check", "review": "Reviewing the turn"}


def short_path(p: str) -> str:
    p = str(p or "")
    for root in ("/app/", "/acceptance/", "/hidden/"):
        if p.startswith(root):
            p = p[len(root):]
            break
    for prefix in ("src/app/", "src/"):
        if p.startswith(prefix):
            p = p[len(prefix):]
            break
    return p if len(p) <= 44 else "…" + p[-43:]


def _args(ev: dict) -> dict:
    a = ev.get("args") or {}
    if isinstance(a, dict) and "_clipped" in a:
        raw = str(a["_clipped"])
        try:
            return json.loads(raw + "\"}")
        except Exception:
            # Large writes are clipped mid-content; the short keys are still readable.
            return {k: json.loads(f'"{v}"') for k, v in re.findall(r'"(file_path|path|command|subagent_type)":\s*"((?:[^"\\]|\\.)*)"', raw)}
    return a if isinstance(a, dict) else {}


def humanize(role: str, tool: str, args: dict) -> str:
    """A tool call in plain words."""
    path = short_path(args.get("file_path") or args.get("path") or "")
    if tool == "write_file":
        return f"writing {path}"
    if tool == "edit_file":
        return f"editing {path}"
    if tool == "read_file":
        return f"reading {path}"
    if tool in ("ls", "glob", "grep"):
        return "looking around the code"
    if tool == "execute":
        cmd = str(args.get("command", "")).strip()
        for key, words in (("pnpm build", "running a production build"), ("typecheck", "type-checking"), ("pnpm lint", "linting"),
                           ("db:generate", "generating a database migration"), ("db:migrate", "migrating the database"),
                           ("pnpm add", "installing a package"), ("pnpm install", "installing packages")):
            if key in cmd:
                return words
        return f"running `{cmd[:40]}`"
    if tool == "task":
        sub = args.get("subagent_type", "a specialist")
        return f"handing off to the {ROLE_NAME.get(sub, sub).lower()}"
    if tool == "run_verification":
        return "running the full verification"
    if tool in ("preview_url",):
        return "checking the app boots cleanly"
    if tool in ("services_logs",):
        return "reading the server logs"
    if tool in ("services_restart",):
        return "restarting the dev server"
    if tool == "ledger_link_check":
        return "linking checks to requirements"
    if tool == "freeze_check_hashes":
        return "freezing the checks so nobody can edit them"
    if tool.startswith("ledger_"):
        return "updating the plan"
    if tool == "request_scope_expansion":
        return "asking to widen the edit scope"
    return tool.replace("_", " ")


# ------------------------------------------------------------------ live state


@dataclass
class LiveState:
    running: bool = False
    mode: str = "idle"                     # idle | plan | build
    step: str | None = None
    done_steps: set[str] = field(default_factory=set)
    failed_steps: set[str] = field(default_factory=set)
    who: str = ""
    activity: str = ""
    detail: str = ""
    started: float = 0.0
    step_started: float = 0.0
    files_written: set[str] = field(default_factory=set)
    files_edited: set[str] = field(default_factory=set)
    commands: int = 0
    errors: int = 0
    checks: tuple[int, int] | None = None
    verify_layers: list[tuple[str, str]] = field(default_factory=list)   # (layer, ok|fail|run)
    tokens: int = 0
    found: list[str] = field(default_factory=list)                     # decisions found while planning
    steering: int = 0

    def begin(self, mode: str) -> None:
        self.__init__()  # type: ignore[misc]
        self.running, self.mode, self.started = True, mode, time.time()
        if mode == "build":
            self.done_steps.add("plan")   # a build only starts from an approved plan

    def enter(self, step: str) -> bool:
        """Move to a step; returns True if it's a new step (print a section header)."""
        if step == self.step:
            return False
        if self.step and self.step not in self.failed_steps:
            self.done_steps.add(self.step)
        self.step, self.step_started = step, time.time()
        self.done_steps.discard(step)
        if step == "verify":
            self.verify_layers = []
        return True


def _elapsed(t: float) -> str:
    s = int(time.time() - t)
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def render_panel(st: LiveState, *, project: str, cost_turn: float, cost_project: float, ledger_summary: str,
                 checks_summary: str | None, preview: str | None, width: int | None = None) -> Text:
    """The pinned live area."""
    frame = SPINNER[int(time.time() * 10) % len(SPINNER)]
    width = (width or shutil.get_terminal_size((120, 40)).columns) - 1
    out = Text()
    if not st.running:
        out.append("  ")
        out.append_text(chip(project))
        out.append(f"  {ledger_summary}", style=MUTED)
        if checks_summary:
            out.append(f"  ·  {checks_summary}", style=OK if "✓" in checks_summary else WARN)
        if preview:
            out.append(f"  ·  {preview}", style=ACCENT_SOFT)
        out.append(f"  ·  ${cost_project:.2f} spent", style=MUTED)
        return _fit(out, width=width, extra=Text("  describe what you want, or /help", style=MUTED))
    # 1. step tracker
    out.append("  ")
    steps = STEPS if st.mode != "plan" else STEPS[:1]
    if "checks" not in st.done_steps and st.step != "checks":   # spec-tester mode: checks are written inside Verify
        steps = [x for x in steps if x[0] != "checks"]
    for i, (key, label) in enumerate(steps):
        if i:
            out.append("  ›  ", style=BORDER)
        if key in st.failed_steps:
            out.append_text(chip(f"✗ {label}", BAD))
        elif key == st.step:
            out.append_text(chip(f"{frame} {label}"))
        elif key in st.done_steps:
            out.append(f"✓ {label}", style=OK)
        else:
            out.append(label, style=MUTED)
    if st.mode == "plan":
        out.append("   nothing is built until you approve", style=MUTED)
    tracker, out = out, Text()
    # 2. what's happening — the step's own clock once it has run a moment, else the turn's
    out.append("  ┃ ", style=ACCENT)
    if st.who:
        out.append(f"{st.who} ", style=f"bold {TEXT}")
    out.append(st.activity or "starting", style=TEXT)
    if st.step_started and time.time() - st.step_started >= 2:
        out.append(f"  {_elapsed(st.step_started)}", style=MUTED)
    elif st.mode == "plan":                      # the build's metrics row already shows the total
        out.append(f"  {_elapsed(st.started)}", style=MUTED)
    if st.detail:
        out.append(f"  {st.detail}", style=MUTED)
    activity, out = out, Text()
    # 3. metrics / live detail
    bits: list[tuple[str, str]] = []
    if st.mode == "plan":
        if st.tokens:
            bits.append((f"{st.tokens:,} tokens", MUTED))
        if st.found:
            bits.append(("◇ " + "  ◇ ".join(st.found[-4:]), ACCENT_SOFT))
    else:
        if st.files_written or st.files_edited:
            bits.append((f"✎ {len(st.files_written)} new · {len(st.files_edited)} edited", ""))
        if st.commands:
            bits.append((f"▶ {st.commands} commands", MUTED))
        if st.verify_layers and st.step == "verify":     # each layer is already a line in the story; just count
            ok = sum(1 for _, s in st.verify_layers if s == "ok")
            bad = sum(1 for _, s in st.verify_layers if s == "fail")
            bits.append((f"{ok} layers ✓" + (f" · {bad} ✗" if bad else ""), BAD if bad else OK))
        if st.checks:
            p, t = st.checks
            bits.append((f"checks {p}/{t}", OK if p == t and t else WARN))
        bits.append((f"${cost_turn:.3f}", MUTED))
        bits.append((f"{_elapsed(st.started)} total", MUTED))
    if st.steering:
        bits.append((f"{st.steering} message(s) queued", ACCENT_SOFT))
    bits.append(("Esc stops · type to steer" if st.mode != "plan" else "Esc stops", MUTED))
    out.append("  ")
    for i, (txt, style) in enumerate(bits):
        if i:
            out.append("  ·  ", style=FAINT)
        out.append(txt, style=style)
    return _fit(tracker, activity, out, width=width)


def _fit(*lines: Text, width: int, extra: Text | None = None) -> Text:
    """Join lines, each cut to the terminal width with an ellipsis, so the pinned panel never wraps."""
    rows = [*lines, *([extra] if extra is not None else [])]
    out = Text()
    for i, line in enumerate(rows):
        line = line.copy()
        line.truncate(max(10, width), overflow="ellipsis")
        if i:
            out.append("\n")
        out.append_text(line)
    return out


def to_ansi(renderable, width: int | None = None) -> str:
    width = width or shutil.get_terminal_size((120, 40)).columns
    buf = io.StringIO()
    Console(file=buf, force_terminal=True, color_system="truecolor", width=width, highlight=False).print(renderable, end="")
    return buf.getvalue()


# ------------------------------------------------------------------ scrollback story


class Story:
    """Turns tracer events into a readable story in scrollback."""

    def __init__(self, console: Console, state: LiveState, *, verbose: Callable[[], bool]) -> None:
        self.c, self.st, self.verbose = console, state, verbose
        self._batch: list[tuple[str, str]] = []   # (kind, path)
        self._batch_t = 0.0
        self._typecheck_note = ""

    def section(self, step: str) -> None:
        self.flush()
        self.c.print()
        self.c.print(Rule(Text.assemble(("● ", ACCENT), (f"{SECTION.get(step, step)} ", f"bold {TEXT}")), style=FAINT, align="left"))

    def flush(self) -> None:
        if not self._batch:
            return
        new = [p for k, p in self._batch if k == "new"]
        edited = [p for k, p in self._batch if k == "edit"]
        parts = []
        if new:
            parts.append(f"wrote {len(new)} file{'s' if len(new) != 1 else ''}")
        if edited:
            parts.append(f"edited {len(edited)}")
        names = list(dict.fromkeys([*new, *edited]))
        shown = ", ".join(names[:4]) + (f" +{len(names) - 4} more" if len(names) > 4 else "")
        line = Text("  ← ", style=ACCENT_SOFT)
        line.append(" · ".join(parts), style="bold")
        if self._typecheck_note:
            line.append(f"  {'✓' if 'clean' in self._typecheck_note else '!'} {self._typecheck_note}",
                        style=OK if "clean" in self._typecheck_note else WARN)
        line.append(f"   {shown}", style=MUTED)
        self.c.print(line, no_wrap=True, overflow="ellipsis")
        self._batch, self._typecheck_note = [], ""

    def on_event(self, ev: dict) -> None:
        """Called from the tracer listener; also updates the live state."""
        st, typ, role = self.st, ev.get("type"), ev.get("role") or ""
        step = ROLE_STEP.get(role)
        if step and st.mode == "build" and st.enter(step):
            self.section(step)
        if typ == "model_start":
            st.who, st.activity, st.detail = ROLE_NAME.get(role, role), "is thinking", ""
            return
        if typ == "tool_start":
            st.who, st.activity = ROLE_NAME.get(role, role), humanize(role, ev.get("tool", ""), _args(ev))
            st.detail = ""
            return
        if typ != "tool_call":
            return
        tool, status, head = ev.get("tool", ""), ev.get("status"), ev.get("result_head") or ""
        args = _args(ev)
        if self.verbose():
            self.c.print(Text(f"    {role} › {tool} {('✗ ' + head[:100]) if status == 'error' else ''}", style=BAD if status == "error" else MUTED))
        if tool in ("write_file", "edit_file") and status != "error":
            path = short_path(args.get("file_path", ""))
            kind = "new" if (tool == "write_file" and path not in st.files_edited and path not in st.files_written) else "edit"
            (st.files_written if kind == "new" else st.files_edited).add(path)
            self._batch.append((kind, path))
            m = re.search(r"typecheck: (clean|\d+ error\(s\) in this file|no errors in this file)", head)
            if m:
                self._typecheck_note = "typecheck clean" if m.group(1) in ("clean", "no errors in this file") else m.group(1)
            if len(self._batch) >= 8:
                self.flush()
        elif tool == "execute":
            st.commands += 1
            cmd = str(args.get("command", ""))
            code = ev.get("exit")
            ok = status != "error" and code == 0
            important = any(k in cmd for k in ("build", "typecheck", "tsc", "lint", "eslint", "db:", "drizzle", "install", "pnpm add"))
            if important:
                # Failing a typecheck mid-build is the loop working, not an alarm: say what was found.
                self.flush()
                if ok:
                    line = Text("  ✓ ", style=OK)
                    line.append(humanize(role, "execute", {"command": cmd}))
                else:
                    line = Text("  ↻ ", style=WARN)
                    line.append(humanize(role, "execute", {"command": cmd}))
                    found = re.search(r"\d+ (?:type|lint) error\(s\)", head)
                    lines = [l.strip() for l in head.splitlines() if l.strip() and not l.startswith(("[", "$", "exit"))]
                    errorish = next((l for l in lines if re.search(r"(?i)\b(error|failed|cannot|not found|unexpected|missing|denied)\b|✗|⨯", l)), "")
                    first = found.group(0) if found else (errorish or "failed")
                    line.append(f"  {first[:70]} · fixing", style=MUTED)
                self.c.print(line, no_wrap=True, overflow="ellipsis")
            elif self.verbose():
                self.c.print(Text(f"    $ {cmd[:100]}  → exit {code}", style=MUTED), no_wrap=True, overflow="ellipsis")
        elif status == "error":
            st.errors += 1

    def verify_layer(self, layer: str, status: str, note: str = "") -> None:
        st = self.st
        st.enter("verify")
        if layer == "check":   # one requirement's freshly written check: a story line, not a layer
            line = Text(f"    {'✓' if status == 'ok' else '✗'} ", style=OK if status == "ok" else BAD)
            line.append(note, style="" if status == "ok" else MUTED)
            self.c.print(line, no_wrap=True, overflow="ellipsis")
            return
        st.who, st.activity = "Verifier", {"typecheck": "type-checking", "lint": "linting", "migrations": "dry-running migrations",
                                          "build": "building a clean copy on a fresh database",
                                          "tester": "checking your spec like a user would", "boot": "checking every page loads",
                                          "open-api": "trying every API change while signed out",
                                          "quick": "rechecking only what failed",
                                          "runtime": "watching for console errors and failed requests",
                                          "e2e": "running the browser checks", "hidden": "running the hidden variants",
                                          "stubs": "scanning for stubs and fake data"}.get(layer, layer)
        st.verify_layers = [x for x in st.verify_layers if x[0] != layer] + [(layer, status)]
        if status == "skip":
            line = Text("  ◌ ", style=MUTED)
            line.append({"tester": "user tests"}.get(layer, layer) + f"  {note}", style=MUTED)
            self.c.print(line, no_wrap=True, overflow="ellipsis")
            return
        if status in ("ok", "fail"):
            line = Text(f"  {'✓' if status == 'ok' else '✗'} ", style=OK if status == "ok" else BAD)
            if layer == "tester" and note.startswith("0 check(s) written"):
                return                                  # nothing happened: say nothing (F99)
            line.append({"e2e": "everything still works", "hidden": "hidden variants", "stubs": "no placeholder code", "boot": "every page loads",
                         "runtime": "no console errors", "build": "clean production build", "tester": "new tests written",
                         "open-api": "API refuses signed-out changes", "quick": "quick recheck"}.get(layer, layer))
            if note:
                line.append(f"  {note}", style=MUTED)
            self.c.print(line, no_wrap=True, overflow="ellipsis")


# ------------------------------------------------------------------ your plan as a checklist

def plan_status(ledger, checks: list) -> list[tuple[str, str, str, str]]:
    """(id, title, state, note) for every requirement: proven (a linked check passed, none failed), failing,
    untested (no check yet), later (deferred). `checks` are the latest verdict's CheckResults."""
    from .ledger import core_ids
    by_id = {c.id: c for c in checks}
    core = set(core_ids(ledger))
    out = []
    for e in ledger.by_status("approved", "done", "deferred"):
        if e.status == "deferred":
            out.append((e.id, e.title, "later", ""))
            continue
        mine = [by_id[c] for c in e.checks if c in by_id]
        bad = [c for c in mine if c.status != "pass"]
        if bad:
            note = (bad[0].symptom or "").splitlines()[0] if bad[0].symptom else ""
            out.append((e.id, e.title, "failing", re.sub(r"^(Error: )?EXPECTATION: ", "", note)[:80]))
        elif mine:
            out.append((e.id, e.title, "proven", ""))
        elif e.id in core:
            out.append((e.id, e.title, "untested", ""))
        else:
            out.append((e.id, e.title, "built", ""))     # a detail: built along the way, not separately proven (F95)
    return out


def plan_line(rows) -> Text:
    """One line after each verification: how much of what you asked for is built and proven."""
    n = {k: sum(1 for r in rows if r[2] == k) for k in ("proven", "failing", "untested", "later", "built")}
    asked = n["proven"] + n["failing"] + n["untested"]
    line = Text("  ◆ your plan  ", style=f"bold {ACCENT}")
    line.append(f"{n['proven']} of {asked} core proven", style=OK if n["proven"] == asked and asked else "")
    if n["failing"]:
        line.append(f"  ·  {n['failing']} failing: ", style=BAD)
        line.append(", ".join(r[1] for r in rows if r[2] == "failing")[:90], style=MUTED)
    if n["untested"]:
        line.append(f"  ·  {n['untested']} not checked yet", style=MUTED)
    if n["built"]:
        line.append(f"  ·  {n['built']} details built", style=MUTED)
    if n["later"]:
        line.append(f"  ·  {n['later']} for later", style=MUTED)
    return line


def plan_checklist(rows) -> Group:
    marks = {"proven": ("✓", OK), "failing": ("✗", BAD), "untested": ("○", MUTED), "later": ("◌", MUTED), "built": ("·", MUTED)}
    lines = []
    for rid, title, state, note in rows:
        m, color = marks[state]
        t = Text(f"{m} ", style=color)
        t.append(title, style="" if state in ("proven", "failing") else MUTED)
        if state == "failing" and note:
            t.append(f"  {note}", style=MUTED)
        if state == "later":
            t.append("  later", style=MUTED)
        lines.append(t)
    return Group(*lines)


# ------------------------------------------------------------------ cards


def welcome_card(project: str, *, preview: str | None, ledger_summary: str, resumed: bool, health: str | None = None) -> Panel:
    t = Table.grid(padding=(0, 2))
    t.add_column(style=MUTED, justify="right"); t.add_column()
    t.add_row("project", Text(project, style="bold"))
    t.add_row("preview", Text(preview or "starting…", style=ACCENT_SOFT if preview else MUTED))
    if health:
        t.add_row("status", Text.assemble(("✓ stack healthy", OK), (f"  {health}", MUTED)))
    t.add_row("plan", Text(ledger_summary if ledger_summary != "empty" else "nothing yet", style=""))
    body: list = [t, Text("")]
    if resumed and ledger_summary != "empty":
        body.append(Text("Ask for a change, or type /checks to see where things stand.", style=MUTED))
    else:
        body.append(Text("What do you want to build?", style="bold"))
        body.append(Text("e.g.  a reading list where I track books I want to read, am reading, or finished", style=MUTED))
    return block(Group(*body), title=Text("appbuilder"), border_style=ACCENT)


def finish_card(*, ok: bool, preview: str | None, checks: tuple[int, int] | None, files: int, seconds: float,
                cost: float, failures: list[str] | None = None, plan_rows=None) -> Panel:
    mins = f"{int(seconds // 60)}m{int(seconds % 60):02d}s"
    head = Text("✓ Your app is ready" if ok else "◐ Not done yet", style=f"bold {OK if ok else WARN}")
    stats = Text()
    asked = [r for r in (plan_rows or []) if r[2] not in ("later", "built")]
    if asked:
        proven = sum(1 for r in asked if r[2] == "proven")
        built = sum(1 for r in (plan_rows or []) if r[2] == "built")
        stats.append(f"{proven} of {len(asked)} core features proven" + (f" · {built} details built" if built else ""),
                     style=OK if ok else WARN)
        stats.append("  ·  ", style=FAINT)
    elif checks:
        stats.append(f"checks {checks[0]}/{checks[1]}", style=OK if ok else WARN)
        stats.append("  ·  ", style=FAINT)
    stats.append(f"{files} files  ·  {mins}  ·  ${cost:.3f}", style=MUTED)
    body: list = [head, stats, Text("")]
    if preview and ok:
        body.append(Text.assemble(("open  ", MUTED), (preview, f"bold {ACCENT_SOFT}")))
    if plan_rows:   # the features you asked for; details are summed up in the line above (F106)
        body += [plan_checklist([r for r in plan_rows if r[2] != "built"]), Text("")]
    for f in (failures or [])[:4]:
        body.append(Text(f"• {f}", style=MUTED))
    body.append(Text(""))
    nxt = ("ask for a change  ·  /checks evidence  ·  /decisions what changed  ·  /deploy go live" if ok
           else "type what to fix, or 'keep going'  ·  /checks evidence  ·  /intent the plan")
    body.append(Text(nxt, style=MUTED))
    return block(Group(*body), border_style=OK if ok else WARN)
