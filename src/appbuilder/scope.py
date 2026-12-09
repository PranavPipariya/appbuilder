"""Multi-turn intent (brief §5.8): reference resolution with a one-line echo, the edit-scope
contract, and ScopeGuard, which enforces it on the builder's writes.

- `resolve_edit` resolves "make it blue" against the ledger, then the most recent diff, then
  the app's routes, in that order; echoes one line; flags genuine ambiguity (two readings
  that would produce different diffs); and routes new features to Plan mode.
- `ScopeGuard` rejects writes outside the declared paths with an instruction to call
  `request_scope_expansion(reason, paths)`. Expansions are granted, logged, and shown in the
  decision report.
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .config import Settings
from .ledger import Ledger
from .models import role_stack
from .supervise import discover_routes
from .trace import Tracer
from .workspace import Project

WRITE_TOOLS = {"write_file", "edit_file", "delete"}
ALWAYS_ALLOWED = ("package.json", "pnpm-lock.yaml", "drizzle/**", "next-env.d.ts")


class Interpretation(BaseModel):
    reading: str
    paths: list[str]


class EditPlan(BaseModel):
    kind: Literal["edit", "correction", "new_feature", "question", "operations"] = Field(
        description="edit = change to something already built; correction = the user says built behavior is wrong and states the right one; "
                    "new_feature = something not in the ledger at all; question = no change requested; "
                    "operations = about deploying, hosting, the database/server setup, keys, domains or this tool itself, "
                    "not about the app's code (e.g. 'deploy it', 'use the database for this one', 'why is it slow')")
    echo: str = Field(description="One line restating exactly what will change and what won't, e.g. 'Primary button on /dashboard → blue; header unchanged'")
    ledger_ids: list[str] = Field(default_factory=list, description="Ledger entries this touches")
    allowed_paths: list[str] = Field(default_factory=list, description="Repo-relative globs under app/ the builder may change, e.g. 'src/app/dashboard/**'")
    corrected_statement: str | None = Field(default=None, description="For a correction: the new, testable statement for the (single) ledger entry it corrects")
    ambiguous: bool = Field(default=False, description="True only if two plausible readings would produce DIFFERENT diffs")
    interpretations: list[Interpretation] = Field(default_factory=list, description="When ambiguous: the 2-3 readings")


RESOLVE_PROMPT = """You resolve a user's follow-up request in an app builder. Resolve what it refers
to in this order: (1) the intent ledger, (2) the most recent change (diff summary), (3) the app's
pages. Then produce an EditPlan: the kind of request, a one-line echo of exactly what will change
and what won't, the ledger entries it touches, and the smallest set of file globs (relative to the
app folder, e.g. 'src/app/dashboard/**', 'src/components/Button.tsx') the builder needs to change.
Mark it ambiguous ONLY if two plausible readings would produce different diffs, and give them.
A request for something not covered by the ledger is a new_feature. Requests about deploying, hosting,
databases, keys or the builder itself are operations, never edits: no app code changes for them."""


async def resolve_edit(request: str, project: Project, ledger: Ledger, *, settings: Settings, tracer: Tracer,
                       model: BaseChatModel | None = None) -> EditPlan:
    try:
        diff_stat = project.git("diff", "--stat", "HEAD~1", "HEAD")[-3000:]
    except RuntimeError:
        diff_stat = "(no previous turn)"
    static, dynamic = discover_routes(project.app)
    files = project.git("ls-files", "src")[:6000]
    payload = {"request": request, "ledger": ledger.render(), "last_change": diff_stat,
               "routes": static + dynamic, "files": files.splitlines()}
    m, mw = role_stack("intent", settings, tracer, model_override=model)
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=RESOLVE_PROMPT, response_format=ToolStrategy(EditPlan))
    plan: EditPlan = (await agent.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload, indent=1)}]}))["structured_response"]
    return plan


@dataclass
class Scope:
    echo: str
    ledger_ids: list[str]
    allowed: list[str]
    expansions: list[dict] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)

    def allows(self, rel_path: str) -> bool:
        rel = rel_path.lstrip("/")
        if rel.startswith("app/"):
            rel = rel[4:]
        pats = [*self.allowed, *ALWAYS_ALLOWED, *(p for e in self.expansions for p in e["paths"])]
        return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.rstrip("/") + "/**") or rel == p for p in pats)


class ScopeGuard(AgentMiddleware):
    """Enforces the edit-scope contract on the builder's file writes (brief §4.7, §5.8)."""

    def __init__(self) -> None:
        super().__init__()
        self.scope: Scope | None = None

    @property
    def name(self) -> str:
        return "ScopeGuard"

    def declare(self, scope: Scope | None) -> None:
        self.scope = scope

    def _check(self, request) -> ToolMessage | None:
        tc = request.tool_call
        if self.scope is None or tc["name"] not in WRITE_TOOLS:
            return None
        path = str((tc.get("args") or {}).get("file_path", ""))
        if not path.startswith("/app/") or self.scope.allows(path[len("/app/"):]):
            return None
        self.scope.blocked.append(path)
        return ToolMessage(
            content=(f"Out of scope: this turn may change {', '.join(self.scope.allowed) or 'nothing'} "
                     f"(\"{self.scope.echo}\"). {path} is outside it. If the change really needs this file, call "
                     "request_scope_expansion(reason, paths) first; the expansion is shown to the user."),
            tool_call_id=tc["id"], name=tc["name"], status="error")

    def wrap_tool_call(self, request, handler):
        return self._check(request) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._check(request) or await handler(request)

    def tool(self) -> StructuredTool:
        class _Expand(BaseModel):
            reason: str = Field(description="Why the edit can't be done within the declared scope")
            paths: list[str] = Field(description="Globs relative to the app folder, e.g. 'src/lib/theme.ts'")

        def expand(reason: str, paths: list[str]) -> str:
            if self.scope is None:
                return "No scope is declared this turn; nothing to expand."
            self.scope.expansions.append({"reason": reason, "paths": paths})
            return f"Scope expanded to include {', '.join(paths)}. This is logged and shown in the decision report."

        return StructuredTool.from_function(func=expand, name="request_scope_expansion", args_schema=_Expand,
                                            description="Ask to change files outside this turn's declared edit scope. Granted, logged, and shown to the user.")
