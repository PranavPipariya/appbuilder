"""The orchestrator deep agent and the session-level middleware.

Phase 1 scope: the orchestrator can talk, inspect the project (read-only) and the
running stack. Intent, builder, verifier and the gates arrive in Phases 2-4 and plug
in here.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .config import Profile, Settings
from .models import role_stack
from .stack import Stack
from .trace import BudgetGuard, Tracer
from .workspace import Project

ORCHESTRATOR_PROMPT = """You are the orchestrator of an app builder that runs in the user's terminal.
The user asks for full-stack web apps; the harness plans them with the user, builds them in a
sandboxed container, verifies them with checks the builder can't edit, previews them locally,
and deploys them only when asked.

Right now (Phase 1 of the harness) you can talk with the user, read the project's files under
/app/ (read-only), and inspect the running stack. You can't change code yet, so don't offer to.

Rules:
- Never claim something works unless a tool result shows it.
- Keep answers short. Use plain language for product users, technical detail for developers.
- If the user sends a message marked as steering while you work, follow it from that point on.
{profile}"""


class SteeringQueue(AgentMiddleware):
    """Messages typed while a run is in progress, injected at the next safe point (A#7).

    A safe point is just before a model call: never in the middle of a tool call.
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


def project_tools(project: Project, stack: Stack) -> list:
    @tool
    def services_status() -> dict[str, str]:
        """Health of the project's containers (db, web, runner)."""
        return stack.status()

    @tool
    def service_logs(service: str, tail: int = 60) -> str:
        """The last `tail` log lines of a service: one of db, web, runner."""
        if service not in ("db", "web", "runner"):
            return "Error: service must be one of db, web, runner."
        text = stack.logs(service, min(max(tail, 1), 300))
        lines = text.splitlines()
        return "\n".join(lines[-tail:])

    @tool
    def preview_url() -> str:
        """The local preview URL, only if the app is up and healthy."""
        if stack.health("web") != "healthy":
            return "The app isn't healthy yet, so there's no preview URL to share."
        return f"http://localhost:{project.meta['port']}"

    return [services_status, service_logs, preview_url]


async def build_orchestrator(
    project: Project,
    stack: Stack,
    settings: Settings,
    tracer: Tracer,
    steering: SteeringQueue,
    budget: BudgetGuard,
    profile: Profile | None,
    checkpointer: AsyncSqliteSaver,
):
    model, mw = role_stack("orchestrator", settings, tracer, budget=budget,
                           idempotent_tools=["services_status", "service_logs", "preview_url", "read_file", "ls", "glob", "grep"])
    backend = CompositeBackend(
        default=StateBackend(),
        routes={"/app/": FilesystemBackend(root_dir=project.app, virtual_mode=True)},
    )
    permissions = [
        FilesystemPermission(operations=["read"], paths=["/app/**"]),
        FilesystemPermission(operations=["write"], paths=["/app/**"], mode="deny"),
    ]
    profile_line = ""
    if profile:
        profile_line = {
            "developer": "\nThe user is a developer: technical detail is welcome.",
            "product": "\nThe user is a product builder: keep everything in product terms, no jargon.",
            "custom": f"\nHow the user wants to work: {profile.note}",
        }[profile.kind]
    return create_deep_agent(
        model=model,
        tools=project_tools(project, stack),
        system_prompt=ORCHESTRATOR_PROMPT.format(profile=profile_line),
        middleware=[steering, *mw],
        backend=backend,
        permissions=permissions,
        checkpointer=checkpointer,
        name="orchestrator",
    )
