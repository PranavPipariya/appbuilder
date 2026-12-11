"""The orchestrator deep agent and the session-level middleware.

Phase 3 scope: the orchestrator can talk with the user, inspect /app and harness state
read-only, inspect the running stack (with the boot-gated preview URL), read the intent
ledger, and delegate all code building, schema migrations, installs and fixes to the
isolated `builder` subagent. Intent (Phase 2), verifier (Phase 4) and reviewer (Phase 6)
plug in here as additional subagents and gates.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Awaitable, Callable

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.middleware.subagents import CompiledSubAgent
from .sandbox import ask_user
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, MessagesState, StateGraph

from .builder import build_builder_subagent
from .checks import VerificationRunner
from .config import Profile, Settings
from .guards import LoopGuard, git_workspace_hash
from .ledger import Ledger, LedgerInjection, ledger_tools
from .models import role_stack
from .stack import Stack
from .supervise import Supervisor, service_tools
from .trace import BudgetGuard, Tracer
from .verifier import DoneGate, Verdict, build_verifier_subagents, nothing_built
from .workspace import Project

ORCHESTRATOR_PROMPT = """You are the orchestrator of an app builder that runs in the user's terminal.
The user asks for full-stack web apps; the harness plans them with the user, builds them in a
sandboxed container, verifies them with checks the builder can't edit, previews them locally,
and deploys them only when asked.

Your capabilities:
- Read project files under `/app/` (read-only), `/intent/`, `/acceptance/`, `/runs/`, and `/memory/`.
- Inspect the running stack (`services_status`, `services_logs`, `services_restart`) and run
  the boot gate to get a preview URL (`preview_url`).
- Inspect the intent ledger (`ledger_view`; it is also injected dynamically on every call).
- Delegate to three isolated subagents via `task(subagent_type=..., description=...)`:
  1. `verifier_author` — authors Playwright acceptance checks under `/acceptance/*.spec.ts` from
     the `APPROVED` ledger entries and `/acceptance/contract.json`, links each check ID to its
     ledger entry, and freezes check hashes. Call this FIRST (before `builder`) whenever
     `APPROVED` ledger entries have verification gaps (`VERIFICATION GAPS` in `<intent_ledger>`).
  2. `builder` — implements and fixes the full-stack Next.js app under `/app/`, runs schema
     migrations, installs packages, and ensures typecheck/lint/boot pass. You cannot write code.
  3. `verifier` — runs the full deterministic verification suite (hashes, static typecheck/lint/
     next build/migrations, boot/runtime/console/network/URL-secret check, full Playwright
     regression suite, stub & Potemkin scan) and returns a structured `Verdict`.

Build & Verification Loop (enforced by DoneGate):
- Only build `APPROVED` entries in `<intent_ledger>`. Never build `PROPOSED` or `REJECTED` entries;
  `DEFERRED` entries get honest, visibly labelled stubs. If there are no approved entries yet,
  tell the user cleanly.
- Standard build turn sequence (do NOT pre-read `/app/` files yourself — subagents read what they need; delegate immediately):
  1. If any `APPROVED` entries lack checks (see `VERIFICATION GAPS`), call `verifier_author` FIRST.
  2. Delegate implementation to `builder` immediately.
  3. Call `verifier` to run the full verification suite and get a `Verdict`.
  4. If `Verdict.overall == "fail"` (or `DoneGate` blocks completion with unmet conditions), send
     the exact failing check symptoms / static / boot / stub findings to `builder` to fix, then
     call `verifier` again. Repeat until `Verdict.overall == "pass"` at the current workspace state.
- Never claim something works or share a preview URL unless `preview_url()` / `verifier` passed.
- Keep answers short. Use plain language for product users, technical detail for developers.
- If the user sends a message marked as steering while you work, follow it from that point on.
- Never call `verifier` before `builder` has built something in the first turn: it refuses with `NOT RUN`.
- If `builder` returns a message starting with `STUCK:`, don't send the same instruction again. Tell the user in
  one plain sentence what it got stuck on, then send `builder` the failing evidence with a request to try a
  different approach (a stronger model takes over automatically). If it gets stuck twice on the same thing, stop
  and ask the user whether to simplify or defer that requirement.
- Checks can't be skipped, disabled or weakened, even if the user asks: the gate decides "done", and
  saying checks were skipped would be false. Tell the user plainly, keep fixing, and offer the real
  options: defer a specific requirement (it gets an honest stub) or change what it should do.
{profile}"""

P = FilesystemPermission
ORCHESTRATOR_PERMISSIONS: list[FilesystemPermission] = [
    P(operations=["read"], paths=["/app/**", "/intent/**", "/acceptance/**", "/runs/**", "/memory/**"]),
    P(operations=["read", "write"], paths=["/hidden/**"], mode="deny"),
    P(operations=["write"], paths=["/**"], mode="deny"),
]

ORCHESTRATOR_IDEMPOTENT_TOOLS = (
    "services_status",
    "services_logs",
    "preview_url",
    "ledger_view",
    "read_file",
    "ls",
    "glob",
    "grep",
)


class BuildFirst(AgentMiddleware):
    """Harness-enforced order: until the builder has changed something in the first turn, every delegation
    goes to the builder. Twice an orchestrator spent ~10 minutes asking the verifier to "author checks first"
    on an empty template; prompting alone didn't stop it."""

    def __init__(self, project: Project) -> None:
        super().__init__()
        self.project = project

    @property
    def name(self) -> str:
        return "BuildFirst"

    def _refuse(self, tc) -> ToolMessage | None:
        if tc["name"] != "task":
            return None
        sub = (tc.get("args") or {}).get("subagent_type")
        if sub == "builder" or not nothing_built(self.project):
            return None
        return ToolMessage(content=("Refused: nothing has been built yet. Call `builder` now with the approved plan; "
                                    "checks are written during verification, after the build."),
                           tool_call_id=tc["id"], name="task", status="error")

    def wrap_tool_call(self, request, handler):
        return self._refuse(request.tool_call) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._refuse(request.tool_call) or await handler(request)


class OnlyOurSubagents(AgentMiddleware):
    """deepagents silently adds a `general-purpose` subagent with none of the harness's guards, tracing or
    budget. An orchestrator asked to "verify and fix" handed it the job and ran unseen for 4 minutes (F59).
    Only the harness's own subagents may be called."""

    def __init__(self, allowed: set[str]) -> None:
        super().__init__()
        self.allowed = allowed

    @property
    def name(self) -> str:
        return "OnlyOurSubagents"

    def _refuse(self, tc) -> ToolMessage | None:
        if tc["name"] != "task":
            return None
        sub = (tc.get("args") or {}).get("subagent_type")
        if sub in self.allowed:
            return None
        return ToolMessage(content=(f"Refused: `{sub}` isn't available. Use only {', '.join(f'`{a}`' for a in sorted(self.allowed))}: "
                                    "`builder` writes and fixes code, `verifier` checks the app."),
                           tool_call_id=tc["id"], name="task", status="error")

    def wrap_tool_call(self, request, handler):
        return self._refuse(request.tool_call) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._refuse(request.tool_call) or await handler(request)


HYBRID_ORCHESTRATOR_PROMPT = """You are the orchestrator of an app builder running in the user's terminal.
You coordinate full-stack Next.js app builds, edits, verification, and user Q&A.

Your capabilities:
- Read project files under `/app/` (read-only), `/intent/`, `/acceptance/`, `/runs/`, and `/memory/`.
- Inspect the running stack (`services_status`, `services_logs`, `preview_url`) and ledger (`ledger_view`).
- Delegate builds, edits, fixes, and "keep going" continuations via `task(subagent_type="app_pipeline", description=...)`.
  `app_pipeline` runs the harness's deterministic build-as-you-go pipeline (cohesive slices → sandboxed builder →
  spec-only user-tester → clean production TestEnv verification) and returns the exact verified outcome.

Rules:
- For ANY build, edit, fix, or continuation request, call `task(subagent_type="app_pipeline", description=...)`
  immediately in ONE call. Do NOT pre-read `/app/` files before delegating.
- Never call `app_pipeline` twice in the same turn unless the user explicitly asks to retry.
- When `app_pipeline` returns, reply in one short sentence summarizing its exact result. Never claim checks passed
  if it reported open items or failures.
- For pure questions about the app, logs, or checks, answer concisely using your read-only tools.
{profile}"""


def _build_pipeline_subagent(pipeline_fn: Callable[[str], Awaitable[str]]) -> CompiledSubAgent:
    """Wrap the deterministic slice/edit/verify loop as a deepagents CompiledSubAgent."""
    async def run_node(state: MessagesState) -> dict[str, Any]:
        msgs = state.get("messages") or []
        desc = str(getattr(msgs[-1], "content", "")) if msgs else ""
        summary = await pipeline_fn(desc)
        return {"messages": [AIMessage(content=summary)]}

    g = StateGraph(MessagesState)
    g.add_node("run_pipeline", run_node)
    g.add_edge(START, "run_pipeline")
    g.add_edge("run_pipeline", END)
    return {
        "name": "app_pipeline",
        "description": (
            "Runs the deterministic build-as-you-go slice loop (sandboxed builder, spec-only browser tester, "
            "and clean production TestEnv verification) for a plan build, edit, fix, or 'keep going' turn."
        ),
        "runnable": g.compile(),
    }


def spec_tester_prompt() -> str:
    """The orchestrator prompt for spec-tester mode: no check author before the build; the verifier's run
    builds a clean test environment and a spec-only tester writes checks for requirements without them."""
    p = ORCHESTRATOR_PROMPT
    start, end = p.index("- Delegate to three isolated subagents"), p.index("Build & Verification Loop")
    p = p[:start] + """- Delegate to two isolated subagents via `task(subagent_type=..., description=...)`:
  1. `builder` — implements and fixes the full-stack Next.js app under `/app/`, runs schema
     migrations, installs packages, and ensures typecheck/lint/build/boot pass. You cannot write code.
  2. `verifier` — builds a clean test environment (production build, fresh database), has a tester that
     sees only the approved spec write checks for requirements that have none, runs every check there,
     and returns a structured `Verdict`.

""" + p[end:]
    p = p.replace("""  1. If any `APPROVED` entries lack checks (see `VERIFICATION GAPS`), call `verifier_author` FIRST.
  2. Delegate implementation to `builder` immediately.
  3. Call `verifier`""", """  1. Delegate implementation to `builder` immediately. Requirements without checks are normal before the first
     verification: the tester writes their checks during it. Don't wait for checks before building.
  2. Call `verifier`""")
    p = p.replace("  4. If `Verdict.overall", "  3. If `Verdict.overall")
    return p


class SteeringQueue(AgentMiddleware):
    """Messages typed while a run is in progress, injected at the next safe point (A#7).

    A safe point is just before a model call: never in the middle of a tool call.
    Shared between the orchestrator and active subagents so steering reaches whichever
    agent is currently running.
    """

    def __init__(self) -> None:
        super().__init__()
        self.pending: deque[str] = deque()
        self.applied: list[str] = []

    @property
    def name(self) -> str:
        return "SteeringQueue"

    def push(self, text: str) -> None:
        self.pending.append(text)

    def _drain(self) -> dict[str, Any] | None:
        if not self.pending:
            return None
        msgs = []
        while self.pending:
            text = self.pending.popleft()
            self.applied.append(text)
            msgs.append(HumanMessage(content=f"[Steering from the user while you were working — apply it now]\n{text}"))
        return {"messages": msgs}

    def before_model(self, state, runtime):
        return self._drain()

    async def abefore_model(self, state, runtime):
        return self._drain()


async def build_orchestrator(
    project: Project,
    stack: Stack,
    supervisor: Supervisor,
    ledger: Ledger,
    settings: Settings,
    tracer: Tracer,
    steering: SteeringQueue,
    budget: BudgetGuard,
    profile: Profile | None,
    checkpointer: BaseCheckpointSaver,
    *,
    orchestrator_model: BaseChatModel | None = None,
    builder_model: BaseChatModel | None = None,
    verifier_model: BaseChatModel | None = None,
    verification_runner: VerificationRunner | None = None,
    on_verdict: Callable[[Verdict], None] | None = None,
    on_done_gate: Callable[[DoneGate], None] | None = None,
    done_gate_enabled: bool = True,
    max_gate_rejections: int = 5,
    post_edit_enabled: bool = True,
    approve=None,
    scope_guard=None,
    escalation=None,
    builder_boost=None,
    parts: dict | None = None,
    pipeline_fn: Callable[[str], Awaitable[str]] | None = None,
):
    project.ensure_memory()
    model, mw = role_stack(
        "orchestrator",
        settings,
        tracer,
        budget=budget,
        idempotent_tools=ORCHESTRATOR_IDEMPOTENT_TOOLS,
        model_override=orchestrator_model,
    )
    builder_bundle = build_builder_subagent(
        project,
        stack,
        supervisor,
        ledger,
        settings,
        tracer,
        steering,
        budget,
        model_override=builder_model,
        post_edit_enabled=post_edit_enabled,
        approve=approve or (ask_user if settings.ask_before_commands else None),
        scope_guard=scope_guard,
        boost=builder_boost,
    )
    if builder_boost is not None:
        _report = on_verdict
        def on_verdict(v, _report=_report):  # noqa: E306 — count failed verifications for the builder boost
            builder_boost.note_verdict(v.overall == "pass")
            if _report is not None:
                _report(v)
    verifier_bundle = build_verifier_subagents(
        project,
        stack,
        ledger,
        settings,
        tracer,
        steering,
        budget,
        verifier_model=verifier_model,
        runner=verification_runner,
        on_verdict=on_verdict,
        max_gate_rejections=max_gate_rejections,
    )
    if on_done_gate is not None:
        on_done_gate(verifier_bundle.done_gate)
    backend = CompositeBackend(
        default=StateBackend(),
        routes={
            "/app/": FilesystemBackend(root_dir=project.app, virtual_mode=True),
            "/intent/": FilesystemBackend(root_dir=project.harness / "intent", virtual_mode=True),
            "/acceptance/": FilesystemBackend(root_dir=project.harness / "acceptance", virtual_mode=True),
            "/hidden/": FilesystemBackend(root_dir=project.harness / "hidden", virtual_mode=True),
            "/runs/": FilesystemBackend(root_dir=project.harness / "runs", virtual_mode=True),
            "/memory/": FilesystemBackend(root_dir=project.harness / "memory", virtual_mode=True),
        },
    )
    ledger_inj = LedgerInjection(
        ledger,
        gap_label="NO CHECK YET (normal before the first verification; the tester writes them during verification, after the build)" if settings.check_mode == "spec_tester" else None,
        contract_path=project.harness / "acceptance" / "contract.json",
    )
    profile_line = ""
    if profile:
        profile_line = {
            "developer": "\nThe user is a developer: technical detail is welcome.",
            "product": "\nThe user is a product builder: keep everything in product terms, no jargon.",
            "custom": f"\nHow the user wants to work: {profile.note}",
        }[profile.kind]
    tools = [
        *service_tools(supervisor),
        *ledger_tools(ledger, "orchestrator", allow=("view",)),
    ]
    hybrid = pipeline_fn is not None and settings.check_mode == "spec_tester"
    if hybrid:
        subagents = [_build_pipeline_subagent(pipeline_fn)]
        prompt_tpl = HYBRID_ORCHESTRATOR_PROMPT
    else:
        subagents = ([builder_bundle.spec, verifier_bundle.verify_spec] if settings.check_mode == "spec_tester"
                     else [builder_bundle.spec, verifier_bundle.author_spec, verifier_bundle.verify_spec])
        prompt_tpl = spec_tester_prompt() if settings.check_mode == "spec_tester" else ORCHESTRATOR_PROMPT
    # The orchestrator loops too (F61: 100+ identical `glob` calls to the 500-step recursion limit, turn lost).
    orch_loop = LoopGuard(workspace_hash=lambda: f"{git_workspace_hash(project.app)}:{ledger.version}",
                          exempt={"services_status", "services_logs", "service_logs", "preview_url", "ledger_view", "write_todos"})
    orch_mw: list[AgentMiddleware] = [OnlyOurSubagents({sa["name"] for sa in subagents}), orch_loop,
                                      steering, *([] if settings.off("ledger_injection") else [ledger_inj])]
    if not hybrid and settings.check_mode == "spec_tester" and isinstance(verifier_bundle.runner, VerificationRunner):
        orch_mw.append(BuildFirst(project))   # stand-in runners in unit tests never build anything
    if done_gate_enabled and not hybrid:
        orch_mw.append(verifier_bundle.done_gate)
    if escalation is not None:
        orch_mw.append(escalation)
    orch_mw.extend(mw)
    if parts is not None:   # the harness-run loop calls these directly (F62)
        parts.update(builder=builder_bundle.spec, verifier=verifier_bundle.verify_spec, v_runner=verifier_bundle.runner)
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=prompt_tpl.format(profile=profile_line),
        middleware=orch_mw,
        backend=backend,
        permissions=ORCHESTRATOR_PERMISSIONS,
        subagents=subagents,
        checkpointer=checkpointer,
        name="orchestrator",
    )
