"""Inline terminal UI (brief §8): finished output goes to normal scrollback; a small live
area at the bottom holds the status line and the input, which stays active while a run
streams above it. Typing during a run queues a steering message; Esc interrupts.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from typing import Any

from langgraph.errors import GraphRecursionError
from .guards import git_workspace_hash
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import ANSI, HTML
from prompt_toolkit.styles import Style
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape as E
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .config import Profile, Settings, write_json
from .intent import check_consistency, apply_plan, draft_intent, run_plan
from .ledger import Ledger
from .orchestrator import SteeringQueue, build_orchestrator
from .plancard import TerminalAnswerer
from .review import latest_report, render_report, revert_change, review_turn
from .scope import Scope, ScopeGuard, resolve_edit
from .escalate import Escalation
from .explorer import explore, judge_screens
from .deploy.flow import DeployFlow
from .kits import compose_env, enable as enable_kits
from .redact import REDACTOR
from .stack import Stack, StackError
from .supervise import Supervisor
from .trace import BudgetExceeded, BudgetGuard, Tracer
from .checks import retire_checks, VerificationRunner
from .verifier import (
    DoneGate,
    Verdict,
    load_latest_run_report,
    load_latest_verdict,
    render_results_table,
    update_verdict_commit_sha,
)
from .workspace import Project
from .models import role_stack
from .ui_live import LiveState, Story, finish_card, plan_line, plan_status, render_panel, to_ansi, welcome_card

from .ui_live import ACCENT, block  # noqa: E402  (opencode palette)
THREAD = {"configurable": {"thread_id": "main"}, "recursion_limit": 500}
LATER = {

}
HELP = [
    ("/status", "project, services, ledger summary, git head"),
    ("/preview", "run the boot gate and print the local preview URL if it passes"),
    ("/intent", "show the current intent ledger"),
    ("/checks", "show the latest verification results table"),
    ("/undo", "revert the last turn commit (reversible git revert)"),
    ("/cost", "spend this turn, by role, and by phase"),
    ("/profile", "change how the harness talks to you"),
    ("/settings", "show settings; `/settings cap 3`, `/settings timeout 30|off`, `/settings model <role> <id>`"),
    ("/plan <request>", "plan a new feature with a plan card; /plan alone shows the approved plan"),
    ("/decisions", "full decision report for the last turn; /revert N reverts unrequested change N"),
    ("/explore /judge", "exploring verifier (finds unlisted bugs) · advisory screenshot judge"),
    ("/deploy", "operational card → pre-deploy gate → verified preview → your approval → production → smoke test"),
    ("/verbose", "toggle raw per-tool events in the scrollback"),
    ("/quit", "leave; the project and its history are kept (`appbuilder resume <name>`)"),
]


KEEP_GOING_RE = re.compile(
    r"(?i)\s*(keep going|continue|go on|carry on|finish( it)?|keep testing|test the rest|fix (it|them|these|everything))\W*\s*"
)


def make_console() -> Console:
    # patch_stdout replaces sys.stdout with a proxy that isn't a TTY; force colours anyway.
    return Console(force_terminal=True, color_system="truecolor", highlight=False, soft_wrap=False)


async def screen_profile(ps: PromptSession, console: Console) -> Profile:
    console.print(block(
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
    console.print("[dim]Saved. Verification is equally strict either way; this only changes how I talk.[/]\n")
    return profile


class Session:
    def __init__(self, project: Project, settings: Settings, profile: Profile | None, console: Console) -> None:
        self.project, self.settings, self.profile, self.console = project, settings, profile, console
        self.stack = Stack(project)
        self.tracer = Tracer(harness_dir=project.harness)
        self.ledger = Ledger(project.harness / "intent")
        self.supervisor = Supervisor(
            self.stack,
            self.tracer,
            notify=lambda msg: self.console.print(f"[#f5a742]↻ {REDACTOR.text(msg)}[/]"),
        )
        self.steering = SteeringQueue()
        self.budget = BudgetGuard(self.tracer, lambda: self.settings.budget_cap_usd)
        self.task: asyncio.Task | None = None
        self.question: asyncio.Future | None = None
        self.activity = "idle"
        self.phase = "build"
        self.run_started: float | None = None
        self.agent = None
        self.parts: dict = {}          # builder spec + verifier runnable for the harness-run loop
        self._active_turn: tuple[int, bool, str] | None = None
        self._pipeline_ran_this_turn: bool = False
        self.checkpointer = None
        self._builder_graph = None
        self.done_gate: DoneGate | None = None
        self.latest_verdict: Verdict | None = load_latest_verdict(project.harness)
        self._turn_verdicts: list[Verdict] = []
        self._subagent_names: dict[str, str] = {}
        self._pending_subagents: deque[str] = deque()
        self._last_subagent_role: str = "subagent"
        self._history: list[str] = []
        self.scope_guard = ScopeGuard()
        self.escalation = Escalation(project, self.ledger)
        from .config import ModelSettings
        from .models import ModelBoost
        strong = settings.builder_boost_model
        self.builder_boost = ModelBoost(
            ModelSettings(model=strong, max_tokens=16000) if strong else None,
            after_failures=settings.boost_after_failed_verifications,
            on_change=lambda reason: self.console.print(Text.from_markup(
                f"  [{ACCENT}]↑[/] switching the builder to a stronger model ({E(reason)})")))
        self.live = LiveState()
        self.verbose = False
        self.story = Story(console, self.live, verbose=lambda: self.verbose)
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

        style = Style.from_dict({"bottom-toolbar": "noreverse bg:default", "bottom-toolbar.text": ""})
        self.ps: PromptSession = PromptSession(key_bindings=kb, bottom_toolbar=self._toolbar, refresh_interval=0.12, style=style)

    # ---- live area
    def _on_trace(self, ev: dict) -> None:
        role = ev.get("role")
        if role and role not in ("orchestrator", "harness", "user"):
            self._last_subagent_role = str(role)
        if self.live.running and self.live.mode == "build":
            try:
                self.story.on_event(ev)
            except Exception:
                pass
        if (ev.get("type") == "tool_call" and ev.get("tool") == "preview_url" and "preview: http" in str(ev.get("result_head", ""))
                and self.live.running and not getattr(self, "_preview_announced", False)):
            # The first build that boots: show the app now, while it's being checked (feels like Lovable: you see it early).
            self._preview_announced = True
            self.console.print(Text.from_markup(
                f"  [bold {ACCENT}]◆ your app is up[/]  [bold #5c9cf5]http://localhost:{self.project.meta['port']}[/]"
                "  [dim]open it while I check it; it keeps updating[/]"))
        if ev.get("type") == "model_start":
            self.activity = f"{role} thinking"
        elif ev.get("type") == "tool_start":
            self.activity = f"{role} → {ev['tool']}"
        elif ev.get("type") in ("model_call", "tool_call"):
            self.activity = "working"

    def _verify_progress(self, layer: str, status: str, note: str = "") -> None:
        if not (self.live.running and self.live.mode == "build"):
            return
        if self.live.step != "verify":
            self.story.section("verify")
        self.story.verify_layer(layer, status, note)
        if layer == "e2e" and status in ("ok", "fail") and "/" in note:
            p, t = note.split()[0].split("/")
            self.live.checks = (int(p), int(t))

    def _on_verdict(self, verdict: Verdict) -> None:
        self.latest_verdict = verdict
        self._turn_verdicts.append(verdict)
        try:
            self.console.print(plan_line(plan_status(self.ledger, verdict.checks)))
        except Exception:
            pass

    def _set_done_gate(self, gate: DoneGate) -> None:
        self.done_gate = gate

    def _toolbar(self):
        self.live.steering = len(self.steering.pending)
        checks = None
        if self.latest_verdict is not None:
            rows = [r for r in plan_status(self.ledger, self.latest_verdict.checks) if r[2] not in ("later", "built")]
            proven = sum(1 for r in rows if r[2] == "proven")
            checks = f"core {proven}/{len(rows)} proven" + (" ✓" if rows and proven == len(rows) else "")
        preview = f"localhost:{self.project.meta['port']}" if self.supervisor.last_boot and self.supervisor.last_boot.ok else None
        try:
            panel = render_panel(self.live, project=self.project.slug, cost_turn=self.tracer.run_cost(),
                                 cost_project=sum(self.tracer.project_cost().values()), ledger_summary=self.ledger.summary(),
                                 checks_summary=checks, preview=preview)
            return ANSI(to_ansi(panel))
        except Exception:
            return self._toolbar_plain()

    def _toolbar_plain(self):
        running = self.task is not None and not self.task.done()
        elapsed = f"{time.time() - self.run_started:.0f}s" if running and self.run_started else ""
        parts = [
            f"<b>{self.project.slug}</b>",
            self.phase,
            f"ledger: {self.ledger.summary()}",
        ]
        if self.latest_verdict is not None:
            passed = sum(1 for c in self.latest_verdict.checks if c.status == "pass")
            total = len(self.latest_verdict.checks)
            parts.append(f"checks {passed}/{total}")
        parts += [
            self.activity if running else "ready",
            f"${self.tracer.run_cost():.3f} turn",
            f"${sum(self.tracer.project_cost().values()):.2f} project",
        ]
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
        self.console.print(Text.from_markup(f"[bold {ACCENT}]?[/] {E(prompt)}"))
        self.question = asyncio.get_running_loop().create_future()
        try:
            return await self.question
        finally:
            self.question = None

    # ---- main loop
    async def start(self) -> None:
        self.project.ensure_memory()
        with self.console.status("starting your project (the app, its database and the test browser)…", spinner="dots"):
            try:
                await asyncio.to_thread(self.stack.up, lambda m: None)
                self.supervisor.start()
                boot = await self.supervisor.gate()
                if boot.ok:
                    pass  # the welcome card shows the preview
                else:
                    self.console.print(f"[#f5a742]⚠[/] stack healthy, but preview withheld:\n{boot.summary()}")
            except StackError as e:
                msg = str(e)
                if "no space left on device" in msg:
                    # F102: Docker's disk filled up; the session used to carry on and "test" containers that didn't exist.
                    self.console.print(Text.from_markup(
                        "[#e06c75]✗ Docker is out of disk space, so your app can't start.[/]\n"
                        "  Free some, then run this again:\n"
                        "  [bold]docker builder prune[/]   (build cache; safe)\n"
                        "  [bold]docker volume prune[/]    (data of apps that aren't running; their local databases go)\n"
                        "  and check your Mac has free space (System Settings → General → Storage)."))
                else:
                    self.console.print(f"[#e06c75]✗ your app's containers didn't start[/]\n{E(REDACTOR.text(msg)[-1500:])}")
                self.console.print(Text.from_markup("[dim]Nothing can be built or checked until they do. Fix the above and run "
                                                    f"`appbuilder resume {self.project.slug}`.[/]"))
                await self.supervisor.stop()
                return
        try:
            async with AsyncSqliteSaver.from_conn_string(str(self.project.checkpoint_db)) as cp:
                runner = VerificationRunner(self.stack, self.ledger, workers=self.settings.playwright_workers,
                                            hidden=not self.settings.off("hidden_variants"), test_env=self.settings.test_env)
                runner.progress = self._verify_progress
                self.agent = await build_orchestrator(
                    self.project, self.stack, self.supervisor, self.ledger,
                    self.settings, self.tracer, self.steering, self.budget, self.profile, cp,
                    verification_runner=runner,
                    on_verdict=self._on_verdict,
                    on_done_gate=self._set_done_gate,
                    scope_guard=self.scope_guard,
                    escalation=self.escalation,
                    builder_boost=self.builder_boost,
                    parts=self.parts,
                    pipeline_fn=self._run_pipeline_subagent,
                )
                self.checkpointer = cp
                ok = self.supervisor.last_boot is not None and self.supervisor.last_boot.ok
                self.console.print(welcome_card(self.project.slug, preview=f"http://localhost:{self.project.meta['port']}" if ok else None,
                                                ledger_summary=self.ledger.summary(), resumed=bool(self.ledger.entries),
                                                health=self.supervisor.last_boot.summary().splitlines()[0] if ok else None))
                await self._show_resume_state()
                with patch_stdout(raw=True):
                    await self._loop()
        finally:
            await self.supervisor.stop()

    async def _show_resume_state(self) -> None:
        state = await self.agent.aget_state(THREAD)
        msgs = state.values.get("messages", []) if state and state.values else []
        last = next((m for m in reversed(msgs) if isinstance(m, AIMessage) and isinstance(m.content, str) and m.content.strip()), None)
        if last:
            self.console.print(block(Markdown(last.content[:1500]), title="resumed · last reply", border_style="dim"))
        if self.ledger.entries:
            self.console.print(Text.from_markup(f"[dim]ledger: {self.ledger.summary()}[/]"))
        if self.latest_verdict is not None:
            self.console.print(render_results_table(self.latest_verdict, ledger=self.ledger))
        if state and state.interrupts:
            self.console.print("[#f5a742]A run was paused waiting for you; send any message to continue it.[/]")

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
                self.console.print(Text.from_markup("[dim]↳ queued; applied at the next safe point[/]"))
                continue
            if not self.ledger.by_status("approved", "done"):
                # Nothing approved yet: every request goes through Plan mode first (brief §5.2).
                self.task = asyncio.create_task(self.plan_turn(text))
            else:
                self.task = asyncio.create_task(self.run_turn(text))
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.console.print(f"[dim]Saved. Resume with: appbuilder resume {self.project.slug}[/]")

    async def deploy_turn(self) -> None:
        self.phase, self.activity = "deploy", "deploying"
        self.tracer.phase = "deploy"
        try:
            flow = DeployFlow(self.project, self.stack, self.ledger, ask=self.ask,
                              say=lambda m: self.console.print(Text(REDACTOR.text(m))))
            out = await flow.run()
            style = "green" if out.ok else "yellow"
            self.console.print(block(E(out.message), title=f"deploy · {out.stage}", title_align="left", border_style=style))
        except asyncio.CancelledError:
            self.console.print("[#f5a742]■ deploy interrupted; the journal makes a re-run safe (nothing runs twice)[/]")
        except Exception as e:
            self.console.print(f"[#e06c75]✗ deploy failed: {type(e).__name__}: {E(REDACTOR.text(str(e))[:400])}[/]")
        finally:
            self.phase, self.activity = "build", "idle"
            self.tracer.phase = "build"

    async def _answer(self, question: str) -> None:
        """Answer a question or an operations request from the session's facts; changes nothing."""
        from langchain.agents import create_agent
        from .deploy.targets import HOME as DEPLOY_HOME
        self.activity = "answering"
        v = self.latest_verdict
        owner = (DEPLOY_HOME / "deploy-db-owner")
        env_names = []
        if (DEPLOY_HOME / "deploy.env").is_file():
            env_names = [l.split("=", 1)[0] for l in (DEPLOY_HOME / "deploy.env").read_text().splitlines() if "=" in l and not l.startswith("#")]
        facts = {
            "project": self.project.slug, "preview": f"http://localhost:{self.project.meta['port']}",
            "plan": self.ledger.summary(),
            "last_verification": (f"{v.overall}, {sum(c.status == 'pass' for c in v.checks)}/{len(v.checks)} checks pass" if v else "none yet"),
            "deploy_target": (self.project.meta.get("deploy") or {}).get("target"),
            "deploy_settings_present": env_names,
            "database_claimed_by": owner.read_text().strip() if owner.is_file() else None,
            "commands": [c for c, _ in HELP],
        }
        prompt = ("You answer the user of a terminal app builder in two to five plain sentences, from the facts given. "
                  "You change nothing. If they want something done, say exactly which command or setting does it "
                  "(e.g. /deploy, a line in ~/.appbuilder/deploy.env). Never invent facts.")
        try:
            m, mw = role_stack("orchestrator", self.settings, self.tracer, trace_role="orchestrator")
            agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=prompt)
            out = await agent.ainvoke({"messages": [HumanMessage(content=json.dumps({"facts": facts, "user": question}))]})
            text = str(out["messages"][-1].content)
        except Exception as e:
            text = self.tracer.provider_block() or f"(couldn't answer: {type(e).__name__})"
        self.console.print()
        self.console.print(Text("◆ ", style=f"bold {ACCENT}"), end="")
        self.console.print(Markdown(REDACTOR.text(text)))
        self.activity = "idle"

    # ---- exploration and the advisory judge
    async def post_verify(self, *, explore_probes: int = 3, judge: bool = True) -> None:
        """After a verified build: a bounded exploring pass and the advisory screenshot judge."""
        try:
            if explore_probes:
                self.activity = "exploring"
                ex = await explore(self.project, self.stack, self.ledger, settings=self.settings, tracer=self.tracer, max_probes=explore_probes)
                flaky = sum(1 for p in ex.probes if p["flaky"])
                head = f"explorer · {len(ex.probes)} probes · {len(ex.findings)} reproduced finding(s)" + (f" · {flaky} flaky, dropped" if flaky else "")
                t = Table(show_header=False, box=None, padding=(0, 1))
                for f in ex.findings:
                    tag = {"bug": "[#e06c75]bug[/]", "drift": "[#f5a742]drift[/]", "unclear": "[dim]unclear[/]"}[f.kind]
                    t.add_row(tag, f"{E(f.title)} [dim]— expected {E(f.expected)}; saw {E(f.observed)}[/]")
                self.console.print(block(t if t.row_count else "[dim]Nothing reproducible found.[/]", title=head, title_align="left", border_style=ACCENT))
                if ex.regression_specs:
                    self.console.print(Text.from_markup(f"[dim]  {len(ex.regression_specs)} reproduced bug(s) added to the regression suite; the next build turn must fix them[/]"))
                if ex.proposed_ids:
                    self.console.print(Text.from_markup(f"[dim]  unclear behavior proposed as ledger entries {', '.join(ex.proposed_ids)} (/intent)[/]"))
            if judge:
                self.activity = "screenshot judge"
                j = await judge_screens(self.project, self.stack, self.ledger, settings=self.settings, tracer=self.tracer)
                warns = j.warnings()
                body = "\n".join(f"⚠ {E(w)}" for w in warns[:8]) or "[dim]No layout warnings.[/]"
                self.console.print(block(body, title=f"visual (advisory, uncalibrated) · {len(j.results)} screenshots · {len(warns)} warning(s)",
                                         title_align="left", border_style="dim"))
        except asyncio.CancelledError:
            self.console.print("[#f5a742]■ interrupted[/]")
        except Exception as e:
            self.console.print(f"[dim]post-verification pass failed: {type(e).__name__}: {E(str(e)[:200])}[/]")
        finally:
            self.activity = "idle"

    # ---- plan mode
    def provide_app_secret(self, name: str, value: str) -> None:
        """A third-party key the user pasted during planning: kept in the project's private secrets file."""
        path = self.project.harness / "secrets.env"
        lines = [l for l in path.read_text().splitlines() if not l.startswith(f"{name}=")]
        path.write_text("\n".join([*lines, f"{name}={value}"]) + "\n")
        path.chmod(0o600)
        REDACTOR.add(name, value)

    async def plan_turn(self, request: str) -> None:
        """Plan mode: intent stage → questions → plan card → approval → ledger + contract → build."""
        if not await self._credit_ok():
            return
        self.tracer.new_run()
        self.tracer.phase = "plan"
        self.phase = "plan"
        self.run_started = time.time()
        self.activity = "intent drafting"
        approved = False
        self.live.begin("plan"); self.live.enter("plan")
        self.live.who, self.live.activity = "Planner", "is reading your request"

        def progress(stage, tokens=0, found=(), glimpse=""):
            lv = self.live
            lv.tokens = max(lv.tokens, tokens)
            if stage == "thinking":
                lv.activity, lv.detail = "is thinking it through", (f"“…{glimpse[-60:].strip()}”" if glimpse else "")
            elif stage == "drafting":
                lv.activity, lv.detail = "is mapping out your app", ""
                for f in found:
                    if f not in lv.found:
                        lv.found.append(f)
            elif stage == "judging":
                lv.activity, lv.detail = "is testing which decisions really change the app", "(a second model checks each one)"
        try:
            self.console.print()
            self.console.print(Text.from_markup(f"[bold {ACCENT}]◆ Planning[/]"))
            result = await draft_intent(request, settings=self.settings, tracer=self.tracer, profile=self.profile,
                                        ledger=self.ledger, history=self._history[-6:], on_progress=progress)
            self.live.running = False
            asked = sum(len(r) for r in result.rounds)
            line = Text("  ")
            n_assumed = len(result.draft.assumptions) + len(result.folded)
            line.append(f"{len(result.draft.stated)} things you asked for", style="bold")
            line.append(f"  ·  {asked} question{'s' if asked != 1 else ''} for you  ·  {len(result.choices)} decided for you  ·  "
                        f"{n_assumed} sensible defaults  ·  {len(result.out_of_scope)} optional extras", style="dim")
            self.console.print(line)
            if asked == 0:
                self.console.print(Text.from_markup("  [dim]Nothing important is unclear, so no questions. Here's the plan.[/]"))
            self.activity = "waiting for you"
            async def checker(card):
                lv = self.live
                lv.running, lv.who, lv.activity, lv.detail = True, "Checker", "is reading the whole plan for contradictions", ""
                try:
                    return await check_consistency(card, settings=self.settings, tracer=self.tracer)
                finally:
                    lv.running = False
            card, review = await run_plan(result, TerminalAnswerer(self), checker=checker)
            if not review.approved:
                self.console.print("[dim]Plan discarded; nothing was built or recorded.[/]")
                return
            made = await asyncio.to_thread(apply_plan, self.ledger, card, review, self.project.harness / "acceptance")
            self._history.append(request)
            self.tracer.write({"type": "plan", "role": "intent", "candidates": len(result.draft.candidates), "asked": asked,
                               "assumed": len(result.folded), "extras_offered": len(card.extras()),
                               "approved": len(made.get("approved", [])), "rejected": len(made.get("rejected", [])),
                               "deferred": len(made.get("deferred", []))})
            self.console.print(Text.from_markup(
                f"[#7fd88f]✓ plan approved[/] [dim]· building it now[/]"))
            env_before = compose_env(self.project)
            new_kits = await asyncio.to_thread(enable_kits, self.project, self.ledger, third_party=bool(card.draft.required_keys))
            if new_kits:
                # Restart only when containers actually change (a new service or a new setting). Realtime, for
                # one, runs on the existing database: restarting cost 3.5 minutes for nothing.
                if compose_env(self.project) != env_before:
                    self.console.print(Text.from_markup(f"[dim]  kits on: {', '.join(new_kits)} · starting the services they need…[/]"))
                    await asyncio.to_thread(self.stack.up, lambda m: None)
                else:
                    self.console.print(Text.from_markup(f"[dim]  kits on: {', '.join(new_kits)} (no restart needed)[/]"))
            approved = True
        except asyncio.CancelledError:
            self.console.print("[#f5a742]■ planning interrupted; nothing was recorded[/]")
        except Exception as e:
            block_msg = self.tracer.provider_block()
            self.console.print(f"[#e06c75]✗ {E(block_msg)}[/]" if block_msg else
                               f"[#e06c75]✗ planning failed: {type(e).__name__}: {E(REDACTOR.text(str(e))[:500])}[/]")
            self.tracer.write({"type": "turn_error", "role": "intent", "error": f"{type(e).__name__}: {e}"})
        finally:
            self.live.running = False
            self.tracer.phase = "build"
            self.phase = "build"
            self.console.print(Text.from_markup(f"[dim]  planned in {time.time() - self.run_started:.0f}s · ${self.tracer.run_cost():.4f}[/]"))
            self.activity = "idle"
        if approved:
            order = ("call `builder` right away with the approved plan, then `verifier`; fix and verify until the gate "
                     "passes (checks are written during verification)" if self.settings.check_mode == "spec_tester"
                     else "author the checks first, then build, then verify until the gate passes")
            await self.run_turn(f"The plan is approved (ledger v{self.ledger.version}). Build it: {order}.", plan_build=True)
            if self.latest_verdict is not None and self.latest_verdict.overall == "pass" and self.settings.explore_after_build and not self.settings.off("explorer"):
                await self.post_verify(explore_probes=3, judge=True)

    # ---- one turn
    async def _scope_edit(self, text: str) -> tuple[str, bool]:
        """Resolve an edit request, echo it, declare its scope. Returns (message, go_to_plan_mode)."""
        self.activity = "resolving request"
        plan = await resolve_edit(text, self.project, self.ledger, settings=self.settings, tracer=self.tracer)
        if plan.kind == "new_feature":
            return text, True
        if plan.kind in ("question", "operations"):
            self._route = plan.kind
            return text, False
        allowed = plan.allowed_paths
        if plan.ambiguous and len(plan.interpretations) >= 2:
            opts = "\n".join(f"  {chr(97 + i)}  {E(it.reading)}" for i, it in enumerate(plan.interpretations[:4]))
            self.console.print(Text.from_markup(f"[bold]Two readings would change different things:[/]\n{opts}"))
            ans = (await self.ask("Which one? (letter, or describe it)")).strip().lower()
            if len(ans) == 1 and "a" <= ans < chr(97 + len(plan.interpretations[:4])):
                chosen = plan.interpretations[ord(ans) - 97]
                plan.echo, allowed = chosen.reading, chosen.paths
            elif ans:
                text = f"{text}\n(The user clarified: {ans})"
        if plan.kind == "correction" and plan.corrected_statement and len(plan.ledger_ids) == 1 and plan.ledger_ids[0] in self.ledger.entries:
            old = self.ledger.correct(plan.ledger_ids[0], plan.corrected_statement, reason=text[:200])
            retire_checks(self.project.harness, old)
            self.console.print(Text.from_markup(f"[dim]ledger {plan.ledger_ids[0]} corrected; its checks ({', '.join(old) or 'none'}) will be rewritten[/]"))
        self.console.print(Text.from_markup(f"[{ACCENT}]↳[/] {E(plan.echo)}"))
        self.scope_guard.declare(Scope(echo=plan.echo, ledger_ids=plan.ledger_ids, allowed=allowed))
        self.tracer.write({"type": "edit_scope", "role": "intent", "kind": plan.kind, "echo": plan.echo,
                           "ledger_ids": plan.ledger_ids, "allowed": allowed, "ambiguous": plan.ambiguous})
        return (f"[Edit scope — {plan.echo}. Ledger: {', '.join(plan.ledger_ids) or 'n/a'}. The builder may change only: "
                f"{', '.join(allowed) or 'nothing'} (or call request_scope_expansion). Everything else must stay as it is.]\n{text}"), False

    async def _credit_ok(self) -> bool:
        """Stop before a turn on a spent key; warn when it's low (F103)."""
        if all(ms.model.startswith("codex/") for ms in self.settings.models.values()):
            return True
        from .models import credit_left
        left = await asyncio.to_thread(credit_left)
        if left is None:
            return True
        if left <= 0.05:
            self.console.print(Text.from_markup(
                f"[#e06c75]✗ Your OpenRouter key has no money left (${left:.2f}).[/] Raise its limit or add credits at "
                "openrouter.ai (Keys / Credits), then try again. Nothing was started."))
            return False
        if left < 2.0:
            self.console.print(Text.from_markup(f"  [#f5a742]◐[/] [dim]OpenRouter key has ${left:.2f} left; a build can stop partway.[/]"))
        return True

    async def run_turn(self, text: str, *, plan_build: bool = False) -> None:
        if not await self._credit_ok():
            return
        self.builder_boost.reset()   # the cheap model gets the first try every turn
        self._preview_announced = False
        self.tracer.new_run()
        self.run_started = time.time()
        self.activity = "starting"
        self._pending_subagents.clear()
        self._turn_verdicts.clear()
        self.scope_guard.declare(None)
        self.escalation.reset()
        base = await asyncio.to_thread(self.project.head)
        request = text
        is_keep_going = bool(KEEP_GOING_RE.fullmatch(text))
        if not plan_build and not is_keep_going and self.ledger.by_status("approved", "done"):
            try:
                text, to_plan = await self._scope_edit(text)
            except asyncio.CancelledError:
                self.console.print("[#f5a742]■ interrupted[/]")
                return
            except Exception as e:
                block_msg = self.tracer.provider_block()
                if block_msg:
                    self.console.print(Text.from_markup(f"[#e06c75]✗ {E(block_msg)}[/]"))
                    return
                to_plan = False
                self.console.print(f"[dim]couldn't work out exactly what to change ({type(e).__name__}); treating it as a change request[/]")
            if to_plan:
                self.console.print(Text.from_markup(f"[dim]That's a new feature, so it goes through Plan mode first.[/]"))
                await self.plan_turn(request)
                return
            route, self._route = getattr(self, "_route", None), None
            if route is not None:
                # Questions and deploy/hosting requests never start a build (F78: "deploy it" and "use the
                # database for this one" ran full build-and-verify loops).
                if route == "operations" and re.search(r"(?i)\b(deploy|ship|publish|go live|production|vercel)\b", request) \
                        and not re.search(r"(?i)\b(why|how|what|when)\b", request):
                    await self.deploy_turn()
                else:
                    await self._answer(request)
                return
        turn = max(int(self.project.meta.get("turn", 0)), self.ledger.turn) + 1
        self.ledger.start_turn(turn)
        self.project.update_meta(turn=turn)
        payload: Any = {"messages": [HumanMessage(content=text)]}
        completed = False
        self.live.begin("build")
        self.live.who, self.live.activity = "Coordinator", "is lining up the work"
        if plan_build:
            self.live.done_steps.add("plan")
            if self.supervisor.last_boot is not None and self.supervisor.last_boot.ok:
                # The dev server hot-reloads: show the app now and let the user watch it come together.
                self.console.print(Text.from_markup(
                    f"  [bold {ACCENT}]◆ watch it come together[/]  [bold #5c9cf5]http://localhost:{self.project.meta['port']}[/]"
                    "  [dim]updates live as it's built; I'll tell you when it's checked[/]"))
        nudges = 0
        self._active_turn = (turn, plan_build, text)
        self._pipeline_ran_this_turn = False
        try:
            if self._pipeline_ready():
                await self._pipeline(text, turn, plan_build=plan_build)
                completed = True
            while not completed:
                try:
                    await self._stream(payload)
                except GraphRecursionError:
                    if nudges >= 2:
                        raise
                    nudges += 1
                    payload = self._recover("it looped to the step limit")
                    continue
                state = await self.agent.aget_state(THREAD)
                if not state.interrupts:
                    msgs = state.values.get("messages", [])
                    last = str(getattr(msgs[-1], "content", "")) if msgs else ""
                    if last.startswith("STUCK:") and nudges < 2:
                        nudges += 1
                        payload = self._recover("it got stuck repeating itself")
                        continue
                    # Safety belt: if the hybrid orchestrator ever returned without invoking app_pipeline on a
                    # build/edit turn, run the deterministic pipeline directly so no turn is silently skipped.
                    if self._pipeline_ready() and not self._pipeline_ran_this_turn:
                        await self._pipeline(text, turn, plan_build=plan_build)
                    completed = True
                    break
                payload = await self._handle_interrupts(state.interrupts)
        except asyncio.CancelledError:
            self.console.print("[#f5a742]■ interrupted[/]")
            self.tracer.write({"type": "cancel", "role": "user"})
            dirty = await asyncio.to_thread(self.project.dirty_files)
            if dirty:
                self.console.print(f"[dim]uncommitted changes kept in app/: {', '.join(dirty[:8])}{' …' if len(dirty) > 8 else ''}[/]")
        except BudgetExceeded as e:
            self.console.print(f"[#f5a742]■ {e}[/] Raise it with [bold]/settings cap <dollars>[/].")
        except Exception as e:  # never lose the session to one failed turn
            block_msg = self.tracer.provider_block()
            self.console.print(f"[#e06c75]✗ {E(block_msg)}[/]" if block_msg else
                               f"[#e06c75]✗ {type(e).__name__}: {E(REDACTOR.text(str(e))[:600])}[/]")
            self.tracer.write({"type": "turn_error", "role": "orchestrator", "error": f"{type(e).__name__}: {e}"})
        finally:
            if completed:
                summary = " ".join(text.strip().splitlines())[:72]
                sha = await asyncio.to_thread(self.project.commit_turn, f"turn {turn}: {summary}")
                if sha:
                    await asyncio.to_thread(update_verdict_commit_sha, self.project, self.tracer.run_id, sha)
                    self.latest_verdict = load_latest_verdict(self.project.harness) or self.latest_verdict
                    self.console.print(Text.from_markup(f"[dim]  saved · /undo takes this turn back[/]"))
                    try:
                        self.activity = "reviewing the turn"
                        expansions = self.scope_guard.scope.expansions if self.scope_guard.scope else []
                        # The per-turn decision report is a developer view; in build-as-you-go it only runs on request
                        # (/decisions) or in classic mode (F106: an empty "Reviewing the turn" after every build).
                        quiet = self.settings.build_mode != "classic"
                        outcome = None if (self.settings.off("decision_report") or quiet) else await review_turn(self.project, self.ledger, request=request, base=base, turn=turn,
                                                    settings=self.settings, tracer=self.tracer, expansions=expansions)
                        if outcome is not None:
                            self.console.print(render_report(json.loads(outcome.path.read_text()), top=3))
                            if outcome.inferred_ids:
                                self.console.print(Text.from_markup(
                                    f"[dim]  {len(outcome.inferred_ids)} reasonable unrequested change(s) recorded as inferred ledger entries "
                                    f"({', '.join(outcome.inferred_ids)}) for you to acknowledge[/]"))
                    except Exception as e:
                        self.console.print(f"[dim]decision report failed: {type(e).__name__}[/]")
            self.story.flush()
            self.live.running = False
            spent = self.tracer.run_cost()
            if self._turn_verdicts and self.settings.build_mode == "classic":   # /checks shows it otherwise (F106)
                v = self.latest_verdict or self._turn_verdicts[-1]
                self.console.print()
                self.console.print(render_results_table(v, ledger=self.ledger, turn_cost_usd=spent))
            v = self.latest_verdict
            if completed and v is not None and self._turn_verdicts:
                passed = sum(1 for c in v.checks if c.status == "pass")
                failures = [f for f in (self.done_gate.last_result.failures if self.done_gate and self.done_gate.last_result else [])]
                self.console.print(finish_card(ok=v.overall == "pass", preview=f"http://localhost:{self.project.meta['port']}",
                                               checks=(passed, len(v.checks)), files=len(self.live.files_written | self.live.files_edited),
                                               seconds=time.time() - self.run_started, cost=spent,
                                               failures=failures if v.overall != "pass" else None,
                                               plan_rows=plan_status(self.ledger, v.checks)))
            if self.done_gate is not None and self.done_gate.blocked_exhausted and self.done_gate.last_result:
                self.console.print(
                    "[#f5a742]⚠ DoneGate stopped after repeated unmet verification conditions:[/]\n"
                    + "\n".join(f"  • {f}" for f in self.done_gate.last_result.failures)
                )
            self.console.print(Text.from_markup(f"[dim]  ${spent:.4f} this turn · {time.time() - self.run_started:.0f}s[/]"))
            self.activity = "idle"

    # ------------------------------------------------------------------ harness-run loop (F62)
    # The model no longer decides what happens next. Build → verify → fix → verify is plain code here; models do
    # what they're good at (writing code, testing like a user). A coordinator model choosing each step wrote its
    # own test suites, handed work to an unguarded helper and looped on file searches (F59–F61).
    MAX_ROUNDS = 6

    def _pipeline_ready(self) -> bool:
        v = self.parts.get("verifier") or {}
        return (self.settings.check_mode == "spec_tester" and "runnable" in v and self.parts.get("builder") is not None
                and self.checkpointer is not None)

    def _builder(self):
        if self._builder_graph is None:
            from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
            from langchain.agents import create_agent
            spec = self.parts["builder"]
            from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware
            trim = ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=60000, keep=6)])   # one memory, kept lean (F95)
            self._builder_graph = create_agent(spec["model"], system_prompt=spec["system_prompt"], tools=spec["tools"],
                                               middleware=[*spec["middleware"], trim, PatchToolCallsMiddleware()],
                                               name="builder", checkpointer=self.checkpointer)
        return self._builder_graph

    async def _run_builder(self, brief: str, thread: str) -> str:
        self.live.who, self.live.activity = "Builder", "is writing the app"
        self.tracer.write({"type": "pipeline_step", "role": "harness", "step": "build", "thread": thread,
                           "backend": self.settings.builder_backend})
        if self.settings.builder_backend == "codex":
            from .codex_builder import run_codex_builder
            if self.steering.pending:
                notes = []
                while self.steering.pending:
                    msg = self.steering.pending.popleft()
                    self.steering.applied.append(msg)
                    notes.append(msg)
                brief = f"{brief}\n\n## User Steering (apply these as well)\n" + "\n".join(f"- {n}" for n in notes)
                self.console.print(Text.from_markup(f"  [{ACCENT}]↳ your message reached the builder[/]"))
            def on_ev(kind: str, text: str) -> None:
                if kind == "files":
                    self.console.print(Text.from_markup(f"  [dim]← edited  {E(text)}[/]"))
                elif kind == "message":
                    first = " ".join(text.splitlines()).strip()[:110]
                    if first:
                        self.console.print(Text.from_markup(f"  [dim]· {E(first)}[/]"))
                elif kind == "cmd":
                    low = text.lower()
                    label = ("generating a database migration" if "db:generate" in low else
                             "migrating the database" if "db:migrate" in low else
                             "type-checking" if "typecheck" in low else
                             "linting" if "pnpm lint" in low else
                             "building production bundle" if "pnpm build" in low else None)
                    if label:
                        self.console.print(Text.from_markup(f"  [#98c379]✓[/] [dim]{label}[/]"))
            return await run_codex_builder(self.project, self.ledger, brief,
                                           settings=self.settings, tracer=self.tracer, on_event=on_ev)
        cfg = {"configurable": {"thread_id": thread}, "recursion_limit": 1000}
        graph, payload = self._builder(), {"messages": [HumanMessage(content=brief)]}
        while True:
            try:
                async for update in graph.astream(payload, cfg, stream_mode="updates"):
                    for node, delta in (update or {}).items():
                        if node == "__interrupt__" or not isinstance(delta, dict):
                            continue
                        for m in delta.get("messages") or []:
                            self._render(m, node, "builder")
            except GraphRecursionError:
                self.console.print(Text.from_markup("  [dim]builder hit its step limit; checking what it has[/]"))
                break
            state = await graph.aget_state(cfg)
            if not state.interrupts:
                break
            payload = await self._handle_interrupts(state.interrupts)
        state = await graph.aget_state(cfg)
        msgs = state.values.get("messages", []) if state and state.values else []
        last = next((m for m in reversed(msgs) if isinstance(m, AIMessage) and isinstance(m.content, str) and m.content.strip()), None)
        return last.content if last else ""

    async def _run_verifier(self) -> str:
        self.live.who, self.live.activity = "Verifier", "is checking it like a user would"
        self.tracer.write({"type": "pipeline_step", "role": "harness", "step": "verify"})
        out = await self.parts["verifier"]["runnable"].ainvoke({"messages": [HumanMessage(content="verify")]})
        msgs = out.get("messages", [])
        return str(msgs[-1].content) if msgs else ""

    async def _run_pipeline_subagent(self, description: str) -> str:
        """Invoked by the hybrid orchestrator via `task(subagent_type='app_pipeline', ...)`."""
        if self._pipeline_ran_this_turn:
            return "The build pipeline already completed for this turn. Reply with a one-sentence summary and do not call any more tools."
        turn, plan_build, text = self._active_turn or (max(int(self.project.meta.get("turn", 0)), self.ledger.turn), False, description)
        self._pipeline_ran_this_turn = True
        return await self._pipeline(text, turn, plan_build=plan_build, via_orchestrator=True)

    async def _pipeline(self, text: str, turn: int, *, plan_build: bool, via_orchestrator: bool = False) -> str:
        if self.settings.build_mode == "classic":
            await self._pipeline_classic(text, turn, plan_build=plan_build)
            return "Classic build pipeline finished."
        from types import SimpleNamespace
        from .ledger import core_ids
        from .loop import CheckRun, Final, make_slices, run_loop
        from .tester import recheck_stuck_checks, run_spec_tester
        from .checks import _load_untestable, _statement_key, extract_all_spec_check_ids
        session, v_runner = self, self.parts.get("v_runner")
        self.tracer.last_model_error = ""
        shown = {"refused": False}

        def to_run(results) -> CheckRun:
            return CheckRun(passed=[c.id for c in results if c.status == "pass"],
                            failed=[(c.id, c.ledger_id or "", c.symptom or "failed") for c in results if c.status != "pass"])

        class Deps:
            async def build(self, brief, thread):
                await session._run_builder(brief, thread)

            def refused(self):
                msg = session.tracer.provider_block()
                if msg and not shown["refused"]:
                    shown["refused"] = True
                    session.console.print(Text.from_markup(f"[#e06c75]✗ {E(msg)}[/]"))
                return bool(msg)

            async def check_slice(self, ids):
                session.live.who, session.live.activity = "Tester", "is trying this slice like a user would"
                session.tracer.write({"type": "pipeline_step", "role": "harness", "step": "slice_check", "ids": ids})
                spec_ids = set(extract_all_spec_check_ids(session.project.harness / "acceptance"))
                entries = [session.ledger.entries[i] for i in ids if i in session.ledger.entries]
                need = [e for e in entries if not any(c in spec_ids for c in e.checks)]
                have = [c for e in entries for c in e.checks if c in spec_ids]
                run = CheckRun()
                if need:
                    outcome = await asyncio.to_thread(run_spec_tester, session.stack, session.ledger, need, env={},
                                                      settings=session.settings, tracer=session.tracer, quick=True,
                                                      time_limit_s=150, max_groups=2)
                    errors = {p.requirement_id: p.error for p in outcome.probes if p.outcome == "fail"}
                    for f in outcome.frozen:
                        if f["outcome"] == "pass":
                            run.passed.append(f["check_id"])
                        else:
                            run.failed.append((f["check_id"], f["requirement_id"], errors.get(f["requirement_id"], f["expectation"])))
                    if outcome.untestable:
                        skip = _load_untestable(session.project.harness)
                        for eid, why in outcome.untestable.items():
                            if eid in session.ledger.entries:
                                skip[eid] = _statement_key(session.ledger.entries[eid])
                                session.ledger.flag_conflict(eid, f"The tester can't check this from the running app: {why}", by="tester")
                        write_json(session.project.harness / "acceptance" / "untestable.json", skip)
                    covered = {f["requirement_id"] for f in outcome.frozen}
                    run.unchecked = [e.id for e in need if e.id not in covered]
                if have and v_runner is not None:
                    more = to_run(await asyncio.to_thread(v_runner.run_checks_dev, have,
                                                          session.project.harness / "runs" / session.tracer.run_id / "slices"))
                    run.passed += more.passed
                    run.failed += more.failed
                return run

            async def rerun(self, check_ids):
                session.live.who, session.live.activity = "Tester", "is re-trying what failed"
                if v_runner is None:
                    return CheckRun()
                return to_run(await asyncio.to_thread(v_runner.run_checks_dev, check_ids,
                                                      session.project.harness / "runs" / session.tracer.run_id / "slices"))

            async def final(self):
                report = await session._run_verifier()
                v = session.latest_verdict
                rr = load_latest_run_report(session.project.harness)
                if v is None:
                    return Final(ok=False, layers_ok=False, report=report)
                layers = bool(v.static_ok and v.boot_ok and v.hashes_ok)
                failed = [(c.id, c.ledger_id or "", c.symptom or "failed") for c in v.checks if c.status != "pass"]
                return Final(ok=v.overall == "pass", layers_ok=layers, failed=failed,
                             unproven=list(rr.missing_ledger_checks) if rr else [], report=report)

            async def recheck(self, failed):
                session.live.who, session.live.activity = "Reviewer", "is checking whether the checks themselves are wrong"
                objs = [SimpleNamespace(id=c, ledger_id=r, title=(session.ledger.entries[r].title if r in session.ledger.entries else c),
                                        symptom=s) for c, r, s in failed]
                retired = await asyncio.to_thread(recheck_stuck_checks, session.project.harness, session.ledger, objs,
                                                  session.project.harness / "runs", settings=session.settings, tracer=session.tracer)
                if retired:
                    session.console.print(Text.from_markup(f"  [dim]↻ {len(retired)} check(s) were wrong, not the app; rewritten later[/]"))
                return retired

            def say(self, msg):
                session.story.flush()
                session.console.print(Text.from_markup(f"[bold {ACCENT}]{E(msg)}[/]" if msg.startswith("◆") else E(msg)))

            def titles(self, ids):
                return "; ".join(f"{i} {session.ledger.entries[i].title}: {session.ledger.entries[i].statement}"
                                 for i in ids if i in session.ledger.entries)

        thread = f"turn{turn}-{self.tracer.run_id}"
        if plan_build:
            core = [(i, self.ledger.entries[i].title, self.ledger.entries[i].statement) for i in core_ids(self.ledger)]
            slices = await make_slices(core, self._slice_model)
            details = len([e for e in self.ledger.by_status("approved", "done")]) - len(core)
            self.console.print(Text.from_markup(
                f"  [dim]Building in {len(slices)} step{'s' if len(slices) != 1 else ''}, each one tried like a user would before the next: "
                f"{E(' → '.join(sl.name for sl in slices))}[/]"))
            out = await run_loop(Deps(), slices, thread=thread)
        elif KEEP_GOING_RE.fullmatch(text):
            rr = load_latest_run_report(self.project.harness)
            untested = [i for i in core_ids(self.ledger)
                        if i in set(getattr(rr, "missing_ledger_checks", []) or []) or self._failing_core(i)]
            if untested:
                core = [(i, self.ledger.entries[i].title, self.ledger.entries[i].statement) for i in untested]
                slices = await make_slices(core, self._slice_model)
                self.console.print(Text.from_markup(
                    f"  [dim]Testing what isn't proven yet, like a user would, and fixing only what fails: "
                    f"{E(' → '.join(sl.name for sl in slices))}[/]"))
                out = await run_loop(Deps(), slices, thread=thread, check_only=True)
            else:
                self.console.print(Text.from_markup("  [dim]Re-running the final check and fixing anything that fails…[/]"))
                out = await run_loop(Deps(), [], thread=thread, check_only=True)
        else:
            brief = (f"The user asked: {text}\n\nMake that change (only that; keep existing visible text, labels and test "
                     "ids as they are unless the change is about them), keep typecheck clean, then stop with one line. "
                     "Don't write tests: the app is checked automatically after you.")
            lv = self.latest_verdict
            if lv is not None and lv.overall != "pass":
                fails = [f"{c.id}: {c.title[:90]} — {(c.symptom or '')[:300]}" for c in lv.checks if c.status != "pass"][:8]
                if fails:
                    brief += "\n\nThese checks failed last time; fix their causes too:\n- " + "\n- ".join(fails)
            out = await run_loop(Deps(), [], thread=thread, edit_brief=brief)
        fin = out.final
        self.tracer.write({"type": "pipeline_done", "role": "harness", "ok": out.ok, "slices": out.slices, "stopped": out.stopped})
        if fin is not None and not out.ok:
            bits = []
            if fin.failed:
                bits.append("not working yet: " + ", ".join(dict.fromkeys(self.ledger.entries[r].title if r in self.ledger.entries else c for c, r, _ in fin.failed[:4])))
            if fin.unproven:
                bits.append("not tested yet: " + ", ".join(self.ledger.entries[u].title if u in self.ledger.entries else u for u in fin.unproven[:6]))
            if not fin.layers_ok:
                bits.append("the production build or boot fails")
            self.console.print(Text.from_markup(
                "  [#f5a742]◐[/] " + E(" · ".join(bits) or "not everything passed") +
                "\n  [dim]type 'keep going' to fix these · /deploy works anyway (it lists what isn't tested)[/]"))
        summary = f"Build finished: {'all checks pass' if out.ok else 'some items open'}; slices {out.slices}."
        if not via_orchestrator:
            await self._note_to_coordinator(text, summary)
        return summary

    def _failing_core(self, rid: str) -> bool:
        v = self.latest_verdict
        e = self.ledger.entries.get(rid)
        return bool(v and e and any(c.id in e.checks and c.status != "pass" for c in v.checks))

    async def _slice_model(self, prompt: str) -> list[dict]:
        """Cheap grouping of core requirements into slices (intent role: Flash)."""
        from langchain.agents import create_agent
        from langchain.agents.structured_output import ToolStrategy
        from pydantic import BaseModel, Field

        class SliceSpec(BaseModel):
            name: str = Field(description="What the user can try after this slice, 2-5 words")
            ids: list[str]

        class Slices(BaseModel):
            slices: list[SliceSpec]

        m, mw = role_stack("intent", self.settings, self.tracer, trace_role="slicer")
        agent = create_agent(model=m, tools=[], middleware=mw, system_prompt="You plan build order for a web app.",
                             response_format=ToolStrategy(Slices))
        res = (await agent.ainvoke({"messages": [HumanMessage(content=prompt)]})).get("structured_response")
        return [s.model_dump() for s in res.slices] if res else []

    async def _pipeline_classic(self, text: str, turn: int, *, plan_build: bool) -> None:
        if plan_build:
            brief = ("Build the approved plan now: every APPROVED requirement in the ledger above, as a complete, working, "
                     "good-looking app. Start writing right away. Make sure typecheck, lint and the dev server are clean, "
                     "then stop with a two-line summary. Don't write tests: a tester checks the app after you.")
        else:
            brief = (f"The user asked: {text}\n\nMake that change (only that; keep existing visible text, labels and test "
                     "ids as they are unless the change is about them), keep typecheck/lint/boot clean, then stop "
                     "with a two-line summary. Don't write tests: the app is verified automatically after you.")
            lv = self.latest_verdict
            if lv is not None and lv.overall != "pass":
                fails = [f"{c.id}: {c.title[:90]} — {(c.symptom or '')[:300]}" for c in lv.checks if c.status != "pass"][:8]
                if fails:
                    brief += ("\n\nThese checks failed at the last verification; fix their causes in the app too:\n- "
                              + "\n- ".join(fails))
        rounds, best, stale, limit, rechecks = 0, -1, 0, self.MAX_ROUNDS, 0
        last_checks = -1
        self.tracer.last_model_error = ""

        def refused() -> bool:
            """The provider refused (budget, credits, key): stop now, say why (F74: the loop kept running
            empty build and verify rounds for 15 minutes on an account with no credit)."""
            msg = self.tracer.provider_block()
            if msg:
                self.tracer.write({"type": "pipeline_done", "role": "harness", "rounds": rounds, "ok": False, "reason": "provider"})
                self.console.print(Text.from_markup(f"[#e06c75]✗ {E(msg)}[/]"))
            return bool(msg)
        lv0 = self.latest_verdict
        prev_failing = {c.id for c in lv0.checks if c.status != "pass"} if (lv0 is not None and not plan_build) else set()
        need_build = True
        while True:
            rounds += 1
            if need_build:
                thread = f"turn{turn}-build{rounds}-{self.tracer.run_id}"
                before = await asyncio.to_thread(git_workspace_hash, self.project.app)
                await self._run_builder(brief, thread)
                if refused():
                    return
                if rounds > 1:
                    if await asyncio.to_thread(git_workspace_hash, self.project.app) == before:
                        # It stopped mid-thought without changing anything (F66): one push, same conversation.
                        self.tracer.write({"type": "pipeline_nudge", "role": "harness", "reason": "no change"})
                        await self._run_builder("You stopped without changing any file, so the failures above still "
                                                "fail. Make the fix now: edit the app code, then stop.", thread)
            report = await self._run_verifier()
            if refused():
                return
            v = self.latest_verdict
            if v is not None and v.overall == "pass":
                self.tracer.write({"type": "pipeline_done", "role": "harness", "rounds": rounds, "ok": True})
                await self._note_to_coordinator(text, f"Built and verified: all {len(v.checks)} checks pass after {rounds} round(s).")
                return
            failing = [c for c in (v.checks if v else []) if c.status != "pass"]
            layers_ok = v is not None and v.static_ok and v.boot_ok and v.hashes_ok and v.stub_scan_ok
            # Same frozen check still failing after the builder changed the app: is the check itself wrong? (F67)
            again = [c for c in failing if c.id in prev_failing]
            # Several checks failing with the same symptom is almost always one shared cause in the checks
            # (a helper, a wrong label), not several app bugs: review them before spending a builder round (F91).
            sig = lambda c: re.sub(r"[0-9a-f]{6,}|\d+", "#", (c.symptom or "")[:120])
            same = [c for c in failing if c.id not in prev_failing and sig(c)
                    and sum(1 for d in failing if sig(d) == sig(c)) >= 2]
            if same and not again:
                again = same
            if again and (need_build or same):
                from .tester import recheck_stuck_checks
                self.live.who, self.live.activity = "Reviewer", "is re-checking checks that keep failing"
                retired = await asyncio.to_thread(recheck_stuck_checks, self.project.harness, self.ledger, again,
                                                  self.project.harness / "runs", settings=self.settings, tracer=self.tracer)
                if retired:
                    self.console.print(Text.from_markup(
                        f"  [dim]↻ {len(retired)} check(s) were wrong, not the app ({', '.join(retired)}); the tester rewrites them[/]"))
                    failing = [c for c in failing if c.id not in retired]
            prev_failing = {c.id for c in failing}
            passed = sum(1 for c in (v.checks if v else []) if c.status == "pass")
            # Only requirements the tester said it can't check from the app are left: that's the user's call,
            # not another round (F69: the loop re-verified a multi-day streak rule forever).
            if not failing and layers_ok:
                from .checks import _load_untestable, accept_unchecked
                rr = load_latest_run_report(self.project.harness)
                gaps = list(rr.missing_ledger_checks) if rr else []
                unreachable = _load_untestable(self.project.harness)
                if gaps and all(g in unreachable for g in gaps):
                    for gid in gaps:
                        e = self.ledger.entries.get(gid)
                        if e is None:
                            continue
                        why = next((c for c in e.conflicts if "can't check" in c), "")[:220]
                        ans = (await self.ask(
                            f"{gid} {e.title} can't be checked automatically ({why or 'needs more than one session'}). "
                            "a to accept it as built without an automated check · d to defer it")).strip().lower()
                        if ans.startswith("d"):
                            self.ledger.set_status(gid, "deferred", by="user", reason="can't be checked automatically")
                        else:
                            accept_unchecked(self.project.harness, e)
                            self.ledger.resolve_conflicts(gid, "accepted as built without an automated check", by="user")
                    need_build = False
                    continue
            # Only requirements without a check yet: nothing for the builder to fix, the tester writes them next run.
            if not failing and layers_ok:
                n_checks = len(v.checks) if v else 0
                if rechecks and n_checks <= last_checks:
                    # A re-verification wrote no new checks: looping again won't either, and the builder has
                    # nothing to fix (F77). Say which requirements are still unproven and let the user decide.
                    rr2 = load_latest_run_report(self.project.harness)
                    gaps2 = list(rr2.missing_ledger_checks) if rr2 else []
                    names = ", ".join(f"{g} {self.ledger.entries[g].title}" for g in gaps2[:6] if g in self.ledger.entries)
                    ans = (await self.ask(
                        f"Everything checked so far passes, but the tester couldn't write checks for {len(gaps2)} "
                        f"requirement(s) ({names}{' …' if len(gaps2) > 6 else ''}). k to keep trying · d to stop here")).strip().lower()
                    if not ans.startswith("k"):
                        self.tracer.write({"type": "pipeline_done", "role": "harness", "rounds": rounds, "ok": False, "reason": "unchecked"})
                        return
                    rechecks = 0
                last_checks = n_checks
            if not failing and layers_ok and rechecks < 3:
                rechecks += 1
                need_build = False
                self.console.print(Text.from_markup("  [dim]↻ all checks so far pass; checking the requirements that have none yet[/]"))
                continue
            need_build = True
            if passed > best:
                best, stale = passed, 0
            else:
                stale += 1
            if rounds >= limit or stale >= 2:
                names = "; ".join(f"{c.id}: {c.title[:60]}" for c in failing[:4]) or "see the results above"
                ans = (await self.ask(f"Still not passing after {rounds} rounds ({names}). "
                                      "k to keep trying with a stronger model · d to stop here")).strip().lower()
                if not ans.startswith("k"):
                    self.tracer.write({"type": "pipeline_done", "role": "harness", "rounds": rounds, "ok": False})
                    await self._note_to_coordinator(text, f"Stopped after {rounds} rounds; still failing: {names}.")
                    return
                self.builder_boost.activate("the user asked to keep trying")
                limit, stale = rounds + 3, 0
            brief = ("Verification failed. Fix the APP so these pass (the checks are right unless the report says a check "
                     "was judged wrong). Don't write tests, don't install test tools, and don't rename visible text, labels or "
                     "test ids that passing checks use (F64). Read the failing check's symptom, find "
                     "the cause in the app code, fix it, keep typecheck/lint/boot clean, then stop with a two-line summary.\n\n"
                     + report[:6000])

    async def _note_to_coordinator(self, request: str, summary: str) -> None:
        """Keep the chat model's memory in step with what the harness did, for later questions and edits."""
        try:
            await self.agent.aupdate_state(THREAD, {"messages": [HumanMessage(content=request), AIMessage(content=summary)]})
        except Exception:
            pass

    def _recover(self, why: str) -> dict:
        """The coordinator went off track (a loop, a stuck stop): the harness, not the user, puts it back on the
        build → verify path with the concrete failures (F61)."""
        self.tracer.write({"type": "auto_continue", "role": "harness", "reason": why})
        self.console.print(Text.from_markup(f"  [#f5a742]↻[/] [dim]the coordinator {why}; putting it back on track[/]"))
        v = self.latest_verdict if self._turn_verdicts else None
        if v is not None and v.overall != "pass":
            fails = [f"{c.id}{f' [{c.ledger_id}]' if c.ledger_id else ''}: {c.title[:90]} — {(c.symptom or '')[:160]}"
                     for c in v.checks if c.status != "pass"][:8]
            msg = ("HARNESS: you were looping, so the harness stopped you. Don't search or read files yourself. Next, "
                   "call `builder` with these failures to fix:\n- " + "\n- ".join(fails or ["see the last verification"]) +
                   "\nThen call `verifier`. Requirements with no check yet are covered by the verifier's tester; "
                   "nobody writes tests.")
        else:
            msg = ("HARNESS: you were looping, so the harness stopped you. Don't search or read files yourself. Next, "
                   "call `verifier` to check the app; if it fails, call `builder` with the failures, then `verifier` again.")
        return {"messages": [HumanMessage(content=msg)]}

    def _subagent_for_namespace(self, ns: tuple[str, ...]) -> str | None:
        if not ns:
            return None
        key = ns[0]
        if key not in self._subagent_names:
            if self._pending_subagents:
                self._subagent_names[key] = self._pending_subagents.popleft()
            else:
                self._subagent_names[key] = self._last_subagent_role
        return self._subagent_names[key]

    async def _stream(self, payload: Any) -> None:
        async for ns, update in self.agent.astream(payload, THREAD, stream_mode="updates", subgraphs=True):
            sub_name = self._subagent_for_namespace(ns)
            for node, delta in (update or {}).items():
                if node == "__interrupt__" or not isinstance(delta, dict):
                    continue
                msgs = delta.get("messages")
                if not isinstance(msgs, list):
                    continue
                for m in msgs:
                    if not ns and isinstance(m, AIMessage):
                        for tc in m.tool_calls:
                            if tc["name"] == "task":
                                sub = str((tc.get("args") or {}).get("subagent_type") or "subagent")
                                self._pending_subagents.append(sub)
                    self._render(m, node, sub_name)

    def _render(self, m: Any, node: str, sub_name: str | None) -> None:
        if not self.verbose:
            if isinstance(m, HumanMessage) and "SteeringQueue" in node:
                self.console.print(Text.from_markup(f"  [{ACCENT}]↳ your message reached the {E(sub_name or 'coordinator')}[/]"))
            elif isinstance(m, AIMessage) and not sub_name and not m.tool_calls:
                if self._pipeline_ran_this_turn:
                    return   # finish card already summarizes the pipeline outcome cleanly
                text = m.content if isinstance(m.content, str) else "".join(b.get("text", "") for b in m.content if isinstance(b, dict))
                if text.strip():
                    self.story.flush()
                    self.console.print()
                    self.console.print(Text("◆ ", style=f"bold {ACCENT}"), end="")
                    self.console.print(Markdown(REDACTOR.text(text)))
            return
        indent = "  " if sub_name else ""
        tag = f"  [dim]\\[{sub_name}][/] " if sub_name else ""
        if isinstance(m, HumanMessage) and "SteeringQueue" in node:
            self.console.print(Text.from_markup(f"{tag}[{ACCENT}]↳ steering applied[/]"))
        elif isinstance(m, AIMessage):
            text = m.content if isinstance(m.content, str) else "".join(b.get("text", "") for b in m.content if isinstance(b, dict))
            if text.strip():
                if sub_name:
                    self.console.print(Text.from_markup(f"  [dim]\\[{sub_name}][/]"))
                self.console.print(Markdown(REDACTOR.text(text)))
            for tc in m.tool_calls:
                args = json.dumps(tc.get("args", {}), default=str)
                self.console.print(Text.from_markup(f"{tag}[{ACCENT}]⏺[/] [bold]{E(tc['name'])}[/][dim]({E(REDACTOR.text(args[:120]))}{'…' if len(args) > 120 else ''})[/]"))
        elif isinstance(m, ToolMessage):
            content = m.content if isinstance(m.content, str) else json.dumps(m.content, default=str)
            first = REDACTOR.text(content.strip().splitlines()[0] if content.strip() else "(empty)")
            style = "red" if m.status == "error" else "dim"
            more = len(content.splitlines()) - 1
            self.console.print(Text.from_markup(f"{indent}  [{style}]⎿ {E(first[:140])}{f'  (+{more} lines)' if more > 0 else ''}[/]"))

    async def _handle_interrupts(self, interrupts) -> Command:
        resume: dict[str, Any] = {}
        for intr in interrupts:
            value = intr.value
            itype = value.get("type") if isinstance(value, dict) else None
            if itype == "budget":
                ans = await self.ask(
                    f"This turn has spent ${value['spent']:.2f} of its ${value['cap']:.2f} cap. "
                    "Type a new cap in dollars to continue, or press Enter to stop."
                )
                try:
                    resume[intr.id] = {"raise_to": float(ans.strip().lstrip("$"))}
                except ValueError:
                    resume[intr.id] = {"stop": True}
            elif itype == "escalation":
                lines = [f"[bold]{E(str(value.get('message', '')))}[/]"]
                if value.get("statement"):
                    lines.append(f"The spec says ({value.get('ledger_id')}): {E(str(value['statement']))}")
                if value.get("symptom"):
                    lines.append(f"What keeps happening: {E(str(value['symptom']))}")
                self.console.print(block("\n".join(lines), title=f"needs your call · {value.get('reason')}", title_align="left", border_style="yellow"))
                ans = (await self.ask("c: <the requirement as it should be> · d to defer it · k to keep trying")).strip()
                if ans.lower().startswith("c:") and len(ans) > 3:
                    resume[intr.id] = {"action": "change", "statement": ans[2:].strip()}
                elif ans.lower() in ("d", "defer"):
                    resume[intr.id] = {"action": "defer"}
                else:
                    resume[intr.id] = {"action": "keep"}
            elif itype == "command_approval":
                cmd = REDACTOR.text(str(value.get("command", "")))
                reason = str(value.get("reason", ""))
                ans = await self.ask(f"Command approval ({reason}): `{cmd}` — run it? [y/N]")
                resume[intr.id] = ans.lower().startswith("y")
            elif itype == "loop":
                msg = str(value.get("message", "Repeated tool call detected."))
                tool = str(value.get("tool", "tool"))
                ans = await self.ask(f"{msg} Allow `{tool}` to run anyway? [y/N]")
                resume[intr.id] = {"allow": ans.lower().startswith("y")}
            elif itype == "edit_churn":
                msg = str(value.get("message", "File edited repeatedly without progress."))
                path = str(value.get("path", "file"))
                ans = await self.ask(f"{msg} Allow further edits to `{path}`? [y/N]")
                resume[intr.id] = {"allow": ans.lower().startswith("y")}
            else:
                ans = await self.ask(f"Approval needed: {REDACTOR.text(json.dumps(value, default=str)[:400])} — approve? [y/N]")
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
            dirty = await asyncio.to_thread(self.project.dirty_files)
            dirty_note = f" · [#f5a742]{len(dirty)} dirty[/]" if dirty else ""
            self.console.print(
                f"project [bold]{self.project.slug}[/] · turn {self.project.meta.get('turn', 0)} · "
                f"ledger {self.ledger.summary()} · app/ at {head[:8]}{dirty_note} · "
                + " · ".join(f"{k} {'[#7fd88f]' if v in ('healthy', 'running') else '[#e06c75]'}{v}[/]" for k, v in status.items())
            )
        elif cmd == "/preview":
            boot = await self.supervisor.gate()
            if boot.ok:
                self.console.print(f"[#7fd88f]✓[/] {boot.summary()}\npreview: [bold]http://localhost:{self.project.meta['port']}[/]")
            else:
                self.console.print(f"[#f5a742]No preview — {boot.summary()}[/]")
        elif cmd == "/plan":
            if args:
                if self.task and not self.task.done():
                    self.console.print("[dim]Wait for the current run to finish (or press Esc).[/]")
                else:
                    self.task = asyncio.create_task(self.plan_turn(text.split(maxsplit=1)[1]))
            else:
                cpath = self.project.harness / "acceptance" / "contract.json"
                if not cpath.exists():
                    self.console.print("[dim]No approved plan yet. Describe what you want to build, or use /plan <request>.[/]")
                else:
                    c = json.loads(cpath.read_text())
                    self.console.print(block(
                        f"[bold]{c.get('goal', '')}[/]\npages: {', '.join(r['path'] for r in c.get('routes', []))}\n"
                        f"ledger: {self.ledger.summary()} (use /intent for every entry)", title="approved plan", border_style=ACCENT))
        elif cmd == "/deploy":
            if self.task and not self.task.done():
                self.console.print("[dim]Wait for the current run to finish (or press Esc).[/]")
            else:
                self.task = asyncio.create_task(self.deploy_turn())
        elif cmd in ("/explore", "/judge"):
            if self.task and not self.task.done():
                self.console.print("[dim]Wait for the current run to finish (or press Esc).[/]")
            else:
                self.task = asyncio.create_task(self.post_verify(explore_probes=5 if cmd == "/explore" else 0, judge=cmd == "/judge"))
        elif cmd == "/verbose":
            self.verbose = not self.verbose
            self.console.print(f"[dim]raw events {'on' if self.verbose else 'off'}[/]")
        elif cmd == "/decisions":
            data = latest_report(self.project)
            self.console.print(render_report(data, top=None) if data else "[dim]No decision report yet.[/]")
        elif cmd == "/revert":
            data = latest_report(self.project)
            if not data or not args or not args[0].isdigit():
                self.console.print("[dim]Usage: /revert N (N from the decision report's u-numbers).[/]")
            else:
                self.console.print(await asyncio.to_thread(revert_change, self.project, data, int(args[0])))
        elif cmd == "/intent":
            self.console.print(block(self.ledger.render(include_rejected=True), title=f"intent ledger · {self.ledger.summary()}", border_style=ACCENT))
        elif cmd == "/checks":
            verdict = self.latest_verdict or load_latest_verdict(self.project.harness)
            if verdict is None:
                self.console.print("[dim]No verification run yet.[/]")
            else:
                self.latest_verdict = verdict
                self.console.print(render_results_table(verdict, ledger=self.ledger))
        elif cmd == "/undo":
            try:
                reverted_sha, subject, new_head = await asyncio.to_thread(self.project.undo_last_turn)
                self.supervisor.last_boot = None
                what = re.sub(r"^turn \d+: ", "", subject)[:80]
                self.console.print(f"[#7fd88f]✓[/] undone: {E(what)} [dim](the app is back to how it was before)[/]")
            except RuntimeError as e:
                self.console.print(f"[#f5a742]{e}[/]")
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
