"""Inline terminal UI (brief §8): finished output goes to normal scrollback; a small live
area at the bottom holds the status line and the input, which stays active while a run
streams above it. Typing during a run queues a steering message; Esc interrupts.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .config import Profile, Settings
from .orchestrator import SteeringQueue, build_orchestrator
from .redact import REDACTOR
from .stack import Stack, StackError
from .trace import BudgetExceeded, BudgetGuard, Tracer
from .workspace import Project

ACCENT = "#8B5CF6"
THREAD = {"configurable": {"thread_id": "main"}, "recursion_limit": 500}
LATER = {
    "/plan": 2, "/intent": 2, "/checks": 4, "/decisions": 6, "/deploy": 8, "/undo": 3,
}
HELP = [
    ("/status", "project, services, git head"),
    ("/preview", "local preview URL (only once the app is healthy)"),
    ("/cost", "spend this turn, by role, and by phase"),
    ("/profile", "change how the harness talks to you"),
    ("/settings", "show settings; `/settings cap 3`, `/settings timeout 30|off`, `/settings model <role> <id>`"),
    ("/plan /intent", "plan card and intent ledger (Phase 2)"),
    ("/checks", "verification results (Phase 4)"),
    ("/decisions", "decision report (Phase 6)"),
    ("/undo", "revert the last turn (Phase 3)"),
    ("/deploy", "preview → approval → production (Phase 8)"),
    ("/quit", "leave; the project and its history are kept (`appbuilder resume <name>`)"),
]


def make_console() -> Console:
    # patch_stdout replaces sys.stdout with a proxy that isn't a TTY; force colours anyway.
    return Console(force_terminal=True, color_system="truecolor", highlight=False, soft_wrap=False)


async def screen_profile(ps: PromptSession, console: Console) -> Profile:
    console.print(Panel.fit(
        "[bold]How do you want to work?[/]\n\n"
        f"  [{ACCENT}]1[/] Developer — show me technical decisions (schema, auth, libraries) and ask technical questions\n"
        f"  [{ACCENT}]2[/] Product builder — keep it in product terms; pick sensible technical defaults and tell me in one line\n\n"
        "[dim]Or describe it in your own words. You can change this any time with /profile.[/]",
        border_style=ACCENT))
    answer = (await ps.prompt_async("› ")).strip()
    if answer in ("1", "developer", "dev"):
        profile = Profile(kind="developer")
    elif answer in ("2", "product", "product builder"):
        profile = Profile(kind="product")
    else:
        profile = Profile(kind="custom", note=answer[:500])
    profile.save()
    console.print(f"[dim]Saved. Verification is equally strict either way; this only changes how I talk.[/]\n")
    return profile


class Session:
    def __init__(self, project: Project, settings: Settings, profile: Profile | None, console: Console) -> None:
        self.project, self.settings, self.profile, self.console = project, settings, profile, console
        self.stack = Stack(project)
        self.tracer = Tracer(harness_dir=project.harness)
        self.steering = SteeringQueue()
        self.budget = BudgetGuard(self.tracer, lambda: self.settings.budget_cap_usd)
        self.task: asyncio.Task | None = None
        self.question: asyncio.Future | None = None
        self.activity = "idle"
        self.phase = "chat"
        self.run_started: float | None = None
        self.agent = None
        self.tracer.on_event(self._on_trace)
        kb = KeyBindings()

        @kb.add("escape", eager=True)
        def _(event):
            self.interrupt()

        @kb.add("c-c")
        def _(event):
            if self.task and not self.task.done():
                self.interrupt()
            else:
                event.app.exit(exception=EOFError)

        self.ps: PromptSession = PromptSession(key_bindings=kb, bottom_toolbar=self._toolbar, refresh_interval=0.5)

    # ---- live area
    def _on_trace(self, ev: dict) -> None:
        if ev.get("type") == "model_start":
            self.activity = f"{ev['role']} thinking"
        elif ev.get("type") == "tool_start":
            self.activity = f"{ev['role']} → {ev['tool']}"
        elif ev.get("type") in ("model_call", "tool_call"):
            self.activity = "working"

    def _toolbar(self):
        running = self.task is not None and not self.task.done()
        elapsed = f"{time.time() - self.run_started:.0f}s" if running and self.run_started else ""
        parts = [f"<b>{self.project.slug}</b>", self.phase,
                 self.activity if running else "ready",
                 f"${self.tracer.run_cost():.3f} turn", f"${sum(self.tracer.project_cost().values()):.2f} project"]
        if elapsed:
            parts.append(elapsed)
        if self.steering.pending:
            parts.append(f"{len(self.steering.pending)} steering queued")
        hint = "Esc interrupts · type to steer" if running else "/help"
        return HTML(" " + " · ".join(parts) + f"   <i>{hint}</i>")

    # ---- control
    def interrupt(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()

    async def ask(self, prompt: str) -> str:
        """Ask the user from inside a run; the main prompt answers it."""
        self.console.print(Text.from_markup(f"[bold {ACCENT}]?[/] {prompt}"))
        self.question = asyncio.get_running_loop().create_future()
        try:
            return await self.question
        finally:
            self.question = None

    # ---- main loop
    async def start(self) -> None:
        self.console.print(Text.from_markup(f"[bold {ACCENT}]appbuilder[/] · project [bold]{self.project.slug}[/] · {self.project.root}"))
        with self.console.status("bringing the stack up (boot gate before any preview URL)…"):
            try:
                await asyncio.to_thread(self.stack.up, lambda m: None)
                self.console.print(f"[green]✓[/] stack healthy · preview [bold]http://localhost:{self.project.meta['port']}[/]")
            except StackError as e:
                self.console.print(f"[red]✗ stack failed to start[/]\n{REDACTOR.text(str(e))[-1500:]}")
        async with AsyncSqliteSaver.from_conn_string(str(self.project.checkpoint_db)) as cp:
            self.agent = await build_orchestrator(self.project, self.stack, self.settings, self.tracer,
                                                  self.steering, self.budget, self.profile, cp)
            await self._show_resume_state()
            with patch_stdout(raw=True):
                await self._loop()

    async def _show_resume_state(self) -> None:
        state = await self.agent.aget_state(THREAD)
        msgs = state.values.get("messages", []) if state and state.values else []
        last = next((m for m in reversed(msgs) if isinstance(m, AIMessage) and isinstance(m.content, str) and m.content.strip()), None)
        if last:
            self.console.print(Panel(Markdown(last.content[:1500]), title="resumed · last reply", border_style="dim"))
        if state and state.interrupts:
            self.console.print("[yellow]A run was paused waiting for you; send any message to continue it.[/]")

    async def _loop(self) -> None:
        while True:
            try:
                text = await self.ps.prompt_async(HTML(f"<style fg='{ACCENT}'>›</style> "))
            except (EOFError, KeyboardInterrupt):
                break
            text = text.strip()
            if self.question is not None and not self.question.done():
                self.question.set_result(text)
                continue
            if not text:
                continue
            if text.startswith("/"):
                if await self.command(text) == "quit":
                    break
                continue
            if self.task and not self.task.done():
                self.steering.push(text)
                self.console.print(Text.from_markup(f"[dim]↳ queued; applied at the next safe point[/]"))
                continue
            self.task = asyncio.create_task(self.run_turn(text))
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.console.print(f"[dim]Saved. Resume with: appbuilder resume {self.project.slug}[/]")

    # ---- one turn
    async def run_turn(self, text: str) -> None:
        self.tracer.new_run()
        self.run_started = time.time()
        self.activity = "starting"
        payload: Any = {"messages": [HumanMessage(content=text)]}
        try:
            while True:
                await self._stream(payload)
                state = await self.agent.aget_state(THREAD)
                if not state.interrupts:
                    break
                payload = await self._handle_interrupts(state.interrupts)
        except asyncio.CancelledError:
            self.console.print("[yellow]■ interrupted[/]")
            self.tracer.write({"type": "cancel", "role": "user"})
            dirty = await asyncio.to_thread(self.project.dirty_files)
            if dirty:
                self.console.print(f"[dim]uncommitted changes kept in app/: {', '.join(dirty[:8])}{' …' if len(dirty) > 8 else ''}[/]")
        except BudgetExceeded as e:
            self.console.print(f"[yellow]■ {e}[/] Raise it with [bold]/settings cap <dollars>[/].")
        except Exception as e:  # never lose the session to one failed turn
            self.console.print(f"[red]✗ {type(e).__name__}: {REDACTOR.text(str(e))[:600]}[/]")
            self.tracer.write({"type": "turn_error", "role": "orchestrator", "error": f"{type(e).__name__}: {e}"})
        finally:
            spent = self.tracer.run_cost()
            self.console.print(Text.from_markup(f"[dim]  ${spent:.4f} this turn · {time.time() - self.run_started:.0f}s[/]"))
            self.activity = "idle"

    async def _stream(self, payload: Any) -> None:
        async for ns, update in self.agent.astream(payload, THREAD, stream_mode="updates", subgraphs=True):
            who = "" if not ns else "  "
            for node, delta in (update or {}).items():
                if node == "__interrupt__" or not isinstance(delta, dict):
                    continue
                msgs = delta.get("messages")
                if not isinstance(msgs, list):
                    continue
                for m in msgs:
                    self._render(m, node, who)

    def _render(self, m: Any, node: str, indent: str) -> None:
        if isinstance(m, HumanMessage) and "SteeringQueue" in node:
            self.console.print(Text.from_markup(f"{indent}[{ACCENT}]↳ steering applied[/]"))
        elif isinstance(m, AIMessage):
            text = m.content if isinstance(m.content, str) else "".join(b.get("text", "") for b in m.content if isinstance(b, dict))
            if text.strip():
                self.console.print(Markdown(REDACTOR.text(text)))
            for tc in m.tool_calls:
                args = json.dumps(tc.get("args", {}), default=str)
                self.console.print(Text.from_markup(f"{indent}[{ACCENT}]⏺[/] [bold]{tc['name']}[/][dim]({REDACTOR.text(args[:120])}{'…' if len(args) > 120 else ''})[/]"))
        elif isinstance(m, ToolMessage):
            content = m.content if isinstance(m.content, str) else json.dumps(m.content, default=str)
            first = REDACTOR.text(content.strip().splitlines()[0] if content.strip() else "(empty)")
            style = "red" if m.status == "error" else "dim"
            more = len(content.splitlines()) - 1
            self.console.print(Text.from_markup(f"{indent}  [{style}]⎿ {first[:140]}{f'  (+{more} lines)' if more > 0 else ''}[/]"))

    async def _handle_interrupts(self, interrupts) -> Command:
        resume: dict[str, Any] = {}
        for intr in interrupts:
            value = intr.value
            if isinstance(value, dict) and value.get("type") == "budget":
                ans = await self.ask(f"This turn has spent ${value['spent']:.2f} of its ${value['cap']:.2f} cap. "
                                     "Type a new cap in dollars to continue, or press Enter to stop.")
                try:
                    resume[intr.id] = {"raise_to": float(ans.strip().lstrip("$"))}
                except ValueError:
                    resume[intr.id] = {"stop": True}
            else:
                ans = await self.ask(f"Approval needed: {json.dumps(value, default=str)[:400]} — approve? [y/N]")
                resume[intr.id] = {"decisions": [{"type": "approve" if ans.lower().startswith("y") else "reject"}]}
        return Command(resume=resume)

    # ---- commands
    async def command(self, text: str) -> str | None:
        cmd, *args = text.split()
        if cmd in ("/quit", "/exit"):
            return "quit"
        if cmd == "/help":
            t = Table(show_header=False, box=None, padding=(0, 2))
            for c, d in HELP:
                t.add_row(f"[{ACCENT}]{c}[/]", d)
            self.console.print(t)
        elif cmd == "/status":
            status = await asyncio.to_thread(self.stack.status)
            head = await asyncio.to_thread(self.project.head)
            self.console.print(f"project [bold]{self.project.slug}[/] · turn {self.project.meta.get('turn', 0)} · app/ at {head[:8]} · "
                               + " · ".join(f"{k} {'[green]' if v in ('healthy', 'running') else '[red]'}{v}[/]" for k, v in status.items()))
        elif cmd == "/preview":
            if self.stack.health("web") == "healthy":
                self.console.print(f"preview: [bold]http://localhost:{self.project.meta['port']}[/]")
            else:
                self.console.print("[yellow]No preview: the app isn't healthy. /status shows why.[/]")
        elif cmd == "/cost":
            self._print_cost()
        elif cmd == "/profile":
            self.profile = await screen_profile(self.ps, self.console)
            self.console.print("[dim]Applies from the next session (the orchestrator's prompt is cached).[/]")
        elif cmd == "/settings":
            self._settings(args)
        elif cmd in LATER:
            self.console.print(f"[dim]{cmd} arrives in Phase {LATER[cmd]}.[/]")
        else:
            self.console.print(f"[dim]Unknown command {cmd}. /help lists them.[/]")
        return None

    def _print_cost(self) -> None:
        t = Table(title="cost", title_justify="left", box=None, padding=(0, 2))
        t.add_column("scope"); t.add_column("$", justify="right")
        t.add_row("this turn", f"{self.tracer.run_cost():.4f}")
        for role in ("orchestrator", "intent", "builder", "verifier", "explorer", "reviewer", "judge"):
            v = self.tracer.run_cost(role)
            if v:
                t.add_row(f"  {role}", f"{v:.4f}")
        for phase, v in sorted(self.tracer.project_cost("phase").items()):
            t.add_row(f"project · {phase}", f"{v:.4f}")
        for model, v in sorted(self.tracer.project_cost("model").items()):
            t.add_row(f"project · {model}", f"{v:.4f}")
        t.add_row("cap per build", f"{self.settings.budget_cap_usd:.2f}")
        self.console.print(t)

    def _settings(self, args: list[str]) -> None:
        s = self.settings
        try:
            if args[:1] == ["cap"]:
                s.budget_cap_usd = float(args[1].lstrip("$")); s.save()
            elif args[:1] == ["timeout"]:
                s.question_timeout_s = None if args[1] == "off" else int(args[1]); s.save()
            elif args[:1] == ["model"]:
                s.models[args[1]] = s.for_role(args[1]).model_copy(update={"model": args[2]}); s.save()
                self.console.print("[dim]Model changes apply from the next session.[/]")
            elif args:
                raise ValueError
        except (IndexError, ValueError, KeyError):
            self.console.print("[dim]Usage: /settings cap 3 · /settings timeout 30|off · /settings model <role> <openrouter-id>[/]")
            return
        t = Table(box=None, padding=(0, 2), show_header=False)
        t.add_row("budget cap per build", f"${s.budget_cap_usd:.2f}")
        t.add_row("question timeout", "off" if s.question_timeout_s is None else f"{s.question_timeout_s}s (mid-build only; Plan mode never times out)")
        t.add_row("playwright workers", str(s.playwright_workers))
        for role in s.models:
            ms = s.for_role(role)
            t.add_row(f"model · {role}", f"{ms.model}  [dim](fallback {ms.fallback}, max {ms.max_tokens} out)[/]")
        self.console.print(t)
