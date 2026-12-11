"""Per-role models and the per-role reliability stack (A#2, A#4, A#5, A#10, A#20, A#23, A#24).

Order matters. For wrap hooks the first middleware is outermost:
  Trace → BudgetGuard → ModelRetry → ModelFallback → ModelRefusal → CacheBreakpoints
so every logical call is traced once, retries and fallbacks happen inside it, refusals
are raised where the fallback can catch them, and cache breakpoints are applied to
whichever model actually serves the call.
"""

from __future__ import annotations

import traceback
from collections.abc import Iterable
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelFallbackMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openrouter import ChatOpenRouter

from .config import ModelSettings, Settings, load_openrouter_key
from .redact import REDACTOR
from .trace import BudgetGuard, CacheBreakpoints, TraceMiddleware, Tracer



def chat_model(ms: ModelSettings, *, model_name: str | None = None) -> BaseChatModel:
    target = model_name or ms.model
    if target.startswith("codex/"):
        from .codex_llm import ChatCodex
        return ChatCodex(
            model_name=target.removeprefix("codex/"),
            reasoning_effort=ms.reasoning_effort or "low",
            timeout_s=ms.timeout_s,
        )
    key = load_openrouter_key()
    REDACTOR.add("OPENROUTER_API_KEY", key)
    kwargs: dict[str, Any] = {}
    if ms.reasoning_effort or ms.show_reasoning:
        kwargs["reasoning"] = {**({"effort": ms.reasoning_effort} if ms.reasoning_effort else {}),
                               **({"exclude": False} if ms.show_reasoning else {})}
    return ChatOpenRouter(
        model_name=target,
        openrouter_api_key=key,
        temperature=ms.temperature,
        # Always cap output: OpenRouter pre-authorizes at the max output cost (Phase 0, F6).
        max_tokens=ms.max_tokens,
        max_retries=0,  # retries live in ModelRetryMiddleware so they're traced and backed off
        timeout=ms.timeout_s * 1000,   # ms; on timeout the fallback model takes the call (F65)
        stream_usage=True,  # usage + billed cost also arrive when the UI streams a call
        **kwargs,
    )


def credit_left() -> float | None:
    """Dollars this OpenRouter key can still spend: the smaller of the key's own limit and the account balance.
    None when it can't be read. A run used to start on a nearly spent key and die mid-build (F103)."""
    import json
    import urllib.request
    try:
        key = load_openrouter_key()
        get = lambda u: json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"Authorization": f"Bearer {key}"}), timeout=10))["data"]
        k = get("https://openrouter.ai/api/v1/key")
        left = [k["limit_remaining"]] if k.get("limit_remaining") is not None else []
        try:
            c = get("https://openrouter.ai/api/v1/credits")
            left.append(float(c["total_credits"]) - float(c["total_usage"]))
        except Exception:
            pass
        return min(left) if left else None
    except Exception:
        return None


class ModelCallTimeout(TimeoutError):
    pass


class CallTimeout(AgentMiddleware):
    """A wall-clock limit on every model call, enforced by the harness. The client's own `timeout` setting is
    ignored by the OpenRouter SDK: a call with a 1 s timeout ran for over 5 minutes, and a smoke run sat 25
    minutes on one tester call (F98). Over the limit, the call is abandoned and raises, so retry and the
    fallback model take over."""

    def __init__(self, seconds: int) -> None:
        super().__init__()
        self.seconds = seconds

    def wrap_model_call(self, request, handler):
        import concurrent.futures as cf
        import contextvars
        ctx = contextvars.copy_context()
        pool = cf.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(ctx.run, handler, request)
        try:
            return fut.result(timeout=self.seconds)
        except cf.TimeoutError:
            raise ModelCallTimeout(f"model call took over {self.seconds}s; abandoned") from None
        finally:
            pool.shutdown(wait=False)

    async def awrap_model_call(self, request, handler):
        import asyncio
        try:
            return await asyncio.wait_for(handler(request), timeout=self.seconds)
        except asyncio.TimeoutError:
            raise ModelCallTimeout(f"model call took over {self.seconds}s; abandoned") from None


def tool_error_observation(exc: Exception, request: Any) -> str:
    """A5: tool failures become instructions the model can act on, never raw stack dumps."""
    name = request.tool_call.get("name", "tool")
    frames = traceback.extract_tb(exc.__traceback__)[-2:]
    where = "; ".join(f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in frames)
    return REDACTOR.text(
        f"Error: `{name}` failed with {type(exc).__name__}: {str(exc)[:500]}\n"
        f"Where: {where or 'n/a'}\n"
        "Next step: check the arguments against the tool description and retry once with corrected "
        "arguments; if it fails the same way, try a different approach or report the blocker."
    )


def role_stack(
    role: str,
    settings: Settings,
    tracer: Tracer,
    *,
    idempotent_tools: Iterable[str] = (),
    budget: BudgetGuard | None = None,
    model_override: BaseChatModel | None = None,
    model_call_limit: int | None = None,
    tool_call_limit: int | None = None,
    trace_role: str | None = None,
) -> tuple[BaseChatModel, list[AgentMiddleware]]:
    """The model and middleware for one role. `trace_role` names it in traces when two agents share a
    model role (the check writer uses the verifier's model but is its own step)."""
    ms = settings.for_role(role)
    model: BaseChatModel = model_override if model_override is not None else chat_model(ms)
    mw: list[AgentMiddleware] = [
        TraceMiddleware(tracer, trace_role or role, settings=ms.model_dump()),
    ]
    if budget is not None:
        mw.append(budget)
    mw += [
        ModelCallLimitMiddleware(run_limit=model_call_limit or settings.model_call_limit_per_run, exit_behavior="end"),
        ToolCallLimitMiddleware(run_limit=tool_call_limit or settings.tool_call_limit_per_run, exit_behavior="end"),
    ]
    if model_override is None:
        mw.append(ModelRetryMiddleware(max_retries=2, initial_delay=1.0, max_delay=30.0))
        if ms.fallback:
            mw.append(ModelFallbackMiddleware(chat_model(ms, model_name=ms.fallback)))
    mw.append(CallTimeout(ms.timeout_s))     # inside retry/fallback: each attempt gets its own limit (F98)
    mw += [
        ModelRefusalMiddleware(),
        CacheBreakpoints(),
        ToolErrorMiddleware(on_error=tool_error_observation),
    ]
    idem = list(idempotent_tools)
    if idem:
        # Only idempotent tools are retried; deploys, migrations, provisioning never are (A#4).
        mw.append(ToolRetryMiddleware(max_retries=2, tools=idem))
    return model, mw


class ModelBoost(AgentMiddleware):
    """Cheap by default, stronger when it struggles. Swaps the role's model for a stronger one after
    `after_failures` failed verifications in a row, or when the loop guard stops a stuck builder. Reset at
    the start of each turn so the cheap model always gets the first try."""

    def __init__(self, strong: "ModelSettings | None", *, after_failures: int = 2, on_change=None) -> None:
        super().__init__()
        self.strong, self.after, self.on_change = strong, after_failures, on_change or (lambda reason: None)
        self._model: BaseChatModel | None = None
        self.active, self.reason, self.failures = False, "", 0

    @property
    def name(self) -> str:
        return "ModelBoost"

    def note_verdict(self, passed: bool) -> None:
        self.failures = 0 if passed else self.failures + 1
        if not passed and self.failures >= self.after:
            self.activate(f"{self.failures} failed verifications in a row")

    def activate(self, reason: str) -> None:
        if self.active or self.strong is None:
            return
        self.active, self.reason = True, reason
        self.on_change(reason)

    def reset(self) -> None:
        self.active, self.reason, self.failures = False, "", 0

    def _swap(self, request):
        if not self.active:
            return request
        if self._model is None:
            self._model = chat_model(self.strong)
        return request.override(model=self._model)

    def wrap_model_call(self, request, handler):
        return handler(self._swap(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._swap(request))
