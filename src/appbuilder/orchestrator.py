"""The orchestrator deep agent and the session-level middleware.

Phase 3 scope: the orchestrator can talk with the user, inspect /app and harness state
read-only, inspect the running stack (with the boot-gated preview URL), read the intent
ledger, and delegate all code building, schema migrations, installs and fixes to the
isolated `builder` subagent. Intent (Phase 2), verifier (Phase 4) and reviewer (Phase 6)
plug in here as additional subagents and gates.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import BaseCheckpointSaver

from .builder import build_builder_subagent
from .config import Profile, Settings
from .ledger import Ledger, LedgerInjection, ledger_tools
from .models import role_stack
from .stack import Stack
from .supervise import Supervisor, service_tools
from .trace import BudgetGuard, Tracer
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
- Delegate ALL code changes, schema migrations, package installs, builds, and bug fixes to the
  `builder` subagent via `task(subagent_type="builder", description=...)`. You cannot write
  files yourself.

Rules:
- Only ask the `builder` to build `APPROVED` entries in `<intent_ledger>`. Never build `PROPOSED`
  or `REJECTED` entries; `DEFERRED` entries get honest, visibly labelled stubs. If the user asks
  to build something and there are no approved entries in the ledger yet, let them know cleanly.
- When delegating to `builder`, delegate right away without pre-reading all of `/app/`
  yourself — `builder` reads the files it needs. Pass a clear task referencing the relevant
  approved ledger entry IDs and any user instructions or steering.
- Never claim something works or share a preview URL unless `preview_url()` (the boot gate)
  shows it passed.
- Keep answers short. Use plain language for product users, technical detail for developers.
- If the user sends a message marked as steering while you work, follow it from that point on.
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
    post_edit_enabled: bool = True,
    approve=None,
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
        approve=approve,
    )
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
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=ORCHESTRATOR_PROMPT.format(profile=profile_line),
        middleware=[steering, ledger_inj, *mw],
        backend=backend,
        permissions=ORCHESTRATOR_PERMISSIONS,
        subagents=[builder_bundle.spec],
        checkpointer=checkpointer,
        name="orchestrator",
    )
