"""Tracing (A#20), the CostMeter and the per-build budget (A#2), and prompt-cache
breakpoints for Anthropic models through OpenRouter (A#10, Phase 0 finding F1).

Every model call and tool call is written as one JSONL line to the run's trace, with
model labels and settings, so every metric derived from it carries the models that
produced it. Cost is OpenRouter's billed amount for the call.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langgraph.types import interrupt

from .redact import REDACTOR

# Set by the lock middleware (Phase 3) so the tracer can report lock wait per tool call.
LOCK_WAIT: contextvars.ContextVar[dict[str, float]] = contextvars.ContextVar("lock_wait", default={})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class Tracer:
    """One per project session. Writes per-run traces and the project cost ledger."""

    harness_dir: Path
    phase: str = "build"
    run_id: str = field(default_factory=lambda: _new_run_id())
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _totals: dict[str, float] = field(default_factory=lambda: defaultdict(float), repr=False)
    _listeners: list[Callable[[dict], None]] = field(default_factory=list, repr=False)

    @property
    def run_dir(self) -> Path:
        return self.harness_dir / "runs" / self.run_id

    def new_run(self) -> str:
        self.run_id = _new_run_id()
        self._totals.clear()
        return self.run_id

    def on_event(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def notify(self, event: dict) -> None:
        """Transient activity (model/tool started) for the live status line; not persisted."""
        for fn in self._listeners:
            fn({"transient": True, **event})

    def write(self, event: dict) -> None:
        event = {"ts": _now(), "run": self.run_id, "phase": self.phase, **event}
        line = json.dumps(REDACTOR.any(event), default=str)
        with self._lock:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            with open(self.run_dir / "trace.jsonl", "a") as f:
                f.write(line + "\n")
            if event["type"] == "model_call" and event.get("error"):
                self.last_model_error = str(event["error"])
            if event["type"] == "model_call":
                with open(self.harness_dir / "cost.jsonl", "a") as f:
                    f.write(line + "\n")
                _append_global_cost(self.harness_dir, event)
                self._totals["usd"] += event.get("usd") or 0.0
                self._totals[f"usd:{event['role']}"] += event.get("usd") or 0.0
        for fn in self._listeners:
            fn(event)

    last_model_error: str = ""

    def provider_block(self) -> str | None:
        """A plain-words reason when the model provider refused the calls (budget, credits, key), so the user
        sees the cause instead of a downstream crash (F73: a $10 OpenRouter workspace budget surfaced as
        "'NoneType' object has no attribute 'candidates'")."""
        e = self.last_model_error
        low = e.lower()
        if any(k in low for k in ("budget", "credits", "insufficient", "402", "payment", "401", "invalid api key", "unauthorized",
                                  "limit exceeded", "key limit", "forbiddenresponse", "paymentrequired", "403")):   # F103
            reason = re.split(r"Error: ", e, maxsplit=1)[-1]
            reason = re.split(r"\s(?:Contact|Limit:|For more)", reason, maxsplit=1)[0].strip()[:240]
            if not reason.endswith("."):
                reason += "."
            hint = ("This key has a total spending limit; raise it (or make a new key) at openrouter.ai → Keys."
                    if "key limit" in low or "per-api key" in low else "Raise the limit or add credits at openrouter.ai.")
            return f"OpenRouter refused the model calls: {reason} {hint} Then type 'keep going'."
        return None

    def run_cost(self, role: str | None = None) -> float:
        return self._totals["usd" if role is None else f"usd:{role}"]

    def project_cost(self, by: str = "phase") -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        path = self.harness_dir / "cost.jsonl"
        if path.exists():
            for line in path.read_text().splitlines():
                row = json.loads(line)
                out[str(row.get(by))] += row.get("usd") or 0.0
        return dict(out)


def _append_global_cost(harness_dir: Path, event: dict) -> None:
    """Every model call also lands in ~/.appbuilder/cost.jsonl, so spend from test runs in
    temporary projects is never lost (the per-project ledger dies with the project)."""
    import os
    home = Path(os.environ.get("APPBUILDER_COST_LEDGER_DIR") or Path.home() / ".appbuilder")
    try:
        home.mkdir(parents=True, exist_ok=True)
        row = {k: event.get(k) for k in ("ts", "run", "phase", "role", "model", "in", "cached", "cache_write", "out", "usd")}
        row["project"] = str(harness_dir.parent)
        with open(home / "cost.jsonl", "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except OSError:
        pass


def _new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def _usage(msg: AIMessage) -> dict[str, Any]:
    um = msg.usage_metadata or {}
    details = um.get("input_token_details") or {}
    md = msg.response_metadata or {}
    return {
        "model": md.get("model_name"),
        "in": um.get("input_tokens", 0),
        "cached": details.get("cache_read") or 0,
        "cache_write": details.get("cache_creation") or 0,
        "out": um.get("output_tokens", 0),
        "reasoning": (um.get("output_token_details") or {}).get("reasoning") or 0,
        "usd": _cost(md),
    }


def _cost(md: dict) -> float | None:
    """What the call actually cost. With bring-your-own-key routing OpenRouter reports cost 0 and the
    provider bills you directly; the real figure is upstream_inference_cost (F46)."""
    cost = md.get("cost")
    upstream = (md.get("cost_details") or {}).get("upstream_inference_cost")
    if not cost and upstream:
        return float(upstream)
    return cost


class TraceMiddleware(AgentMiddleware):
    """Records every model call and tool call for one role."""

    def __init__(self, tracer: Tracer, role: str, settings: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.tracer, self.role, self.settings = tracer, role, settings or {}

    @property
    def name(self) -> str:
        return f"Trace[{self.role}]"

    def _model_event(self, request, response, t0: float, error: str | None = None) -> None:
        ev: dict[str, Any] = {"type": "model_call", "role": self.role, "settings": self.settings,
                              "latency_ms": round((time.perf_counter() - t0) * 1000), "n_messages": len(request.messages)}
        if error:
            ev.update({"error": error, "usd": 0.0})
        else:
            msgs = response.result if isinstance(response.result, list) else [response.result]
            ai = next((m for m in msgs if isinstance(m, AIMessage)), None)
            if ai is not None:
                ev.update(_usage(ai))
                ev["tool_calls"] = [tc["name"] for tc in ai.tool_calls]
                text = ai.content if isinstance(ai.content, str) else "".join(b.get("text", "") for b in ai.content if isinstance(b, dict))
                if text.strip():
                    ev["text_head"] = text.strip()[:300]  # for the claim–evidence gap metric (§6.12)
        self.tracer.write(ev)

    def wrap_model_call(self, request, handler):
        t0 = time.perf_counter()
        self.tracer.notify({"type": "model_start", "role": self.role})
        try:
            response = handler(request)
        except Exception as e:
            self._model_event(request, None, t0, error=f"{type(e).__name__}: {e}")
            raise
        self._model_event(request, response, t0)
        return response

    async def awrap_model_call(self, request, handler):
        t0 = time.perf_counter()
        self.tracer.notify({"type": "model_start", "role": self.role})
        try:
            response = await handler(request)
        except Exception as e:
            self._model_event(request, None, t0, error=f"{type(e).__name__}: {e}")
            raise
        self._model_event(request, response, t0)
        return response

    def _tool_event(self, request, result, t0: float, error: str | None = None) -> None:
        tc = request.tool_call
        ev: dict[str, Any] = {"type": "tool_call", "role": self.role, "tool": tc["name"], "id": tc.get("id"),
                              "args": _clip(tc.get("args")), "duration_ms": round((time.perf_counter() - t0) * 1000),
                              "lock_wait_ms": round(LOCK_WAIT.get().get(tc.get("id") or "", 0.0) * 1000)}
        if error:
            ev["error"] = error
        elif isinstance(result, ToolMessage):
            content = result.content if isinstance(result.content, str) else json.dumps(result.content, default=str)
            ev.update({"status": result.status, "result_chars": len(content), "result_head": content[:300]})
            if tc["name"] == "execute" and (code := exit_code(content)) is not None:
                ev["exit"] = code
        self.tracer.write(ev)

    def wrap_tool_call(self, request, handler):
        t0 = time.perf_counter()
        self.tracer.notify({"type": "tool_start", "role": self.role, "tool": request.tool_call["name"], "args": _clip(request.tool_call.get("args"), 400)})
        try:
            result = handler(request)
        except Exception as e:
            self._tool_event(request, None, t0, error=f"{type(e).__name__}: {e}")
            raise
        self._tool_event(request, result, t0)
        return result

    async def awrap_tool_call(self, request, handler):
        t0 = time.perf_counter()
        self.tracer.notify({"type": "tool_start", "role": self.role, "tool": request.tool_call["name"], "args": _clip(request.tool_call.get("args"), 400)})
        try:
            result = await handler(request)
        except Exception as e:
            self._tool_event(request, None, t0, error=f"{type(e).__name__}: {e}")
            raise
        self._tool_event(request, result, t0)
        return result


_EXIT = re.compile(r"\[exit (-?\d+)\]\s*$|^exit (-?\d+) ·")


def exit_code(content: str) -> int | None:
    """The sandbox reports the exit code at the end of short output or the start of shaped output."""
    if content.startswith(("Refused:", "Not run:")):
        return 126
    m = _EXIT.search(content.rstrip()) or _EXIT.search(content[:200])
    if m:
        return int(m.group(1) or m.group(2))
    # deepagents appends "[Command succeeded with exit code N]" after our "[exit N]" (F63: every passing
    # typecheck showed as "failed · fixing")
    tail = re.findall(r"\[exit (-?\d+)\]|exit code (-?\d+)\]", content[-400:])
    return int(tail[-1][0] or tail[-1][1]) if tail else None


def _clip(obj: Any, limit: int = 2000) -> Any:
    s = json.dumps(obj, default=str)
    return obj if len(s) <= limit else {"_clipped": s[:limit], "_chars": len(s)}


class BudgetExceeded(RuntimeError):
    pass


class BudgetGuard(AgentMiddleware):
    """Pauses before a model call once the build's spend reaches the cap, and asks.

    The interrupt payload is {"type": "budget", "spent": x, "cap": y}; resuming with
    {"raise_to": new_cap} continues, anything else stops the run cleanly.
    """

    def __init__(self, tracer: Tracer, cap_usd: Callable[[], float]) -> None:
        super().__init__()
        self.tracer, self.cap_usd = tracer, cap_usd
        self.override: float | None = None

    @property
    def name(self) -> str:
        return "BudgetGuard"

    def _check(self) -> None:
        cap = self.override if self.override is not None else self.cap_usd()
        spent = self.tracer.run_cost()
        if spent >= cap:
            answer = interrupt({"type": "budget", "spent": round(spent, 4), "cap": cap})
            if isinstance(answer, dict) and answer.get("raise_to", 0) > spent:
                self.override = float(answer["raise_to"])
                return
            raise BudgetExceeded(f"Build stopped at ${spent:.2f} (cap ${cap:.2f}).")

    def before_model(self, state, runtime):
        self._check()
        return None

    async def abefore_model(self, state, runtime):
        self._check()
        return None


class CacheBreakpoints(AgentMiddleware):
    """Marks Anthropic prompt-cache breakpoints for calls routed through OpenRouter.

    Without this, Anthropic models get 0% cache hits through OpenRouter (Phase 0 spike 8).
    Breakpoint 1: end of the system prompt (stable prefix incl. tool schemas).
    Breakpoint 2: the last message that isn't a dynamic tail injection, so the growing
    conversation is cached too. Dynamic tails (ledger, scope, status) carry
    `additional_kwargs["appbuilder_dynamic"] = True` and sit after the breakpoint.
    Other providers cache automatically and are left untouched.
    """

    @property
    def name(self) -> str:
        return "CacheBreakpoints"

    @staticmethod
    def applies(model: Any) -> bool:
        name = getattr(model, "model_name", "") or getattr(model, "model", "") or ""
        return str(name).startswith("anthropic/")

    def _mark(self, request):
        if not self.applies(request.model):
            return request
        sys_msg = request.system_message
        if sys_msg is not None:
            sys_msg = SystemMessage(content=_with_cache_control(sys_msg.content))
        messages = list(request.messages)
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if m.additional_kwargs.get("appbuilder_dynamic") or not _has_text(m.content):
                continue
            messages[i] = m.model_copy(update={"content": _with_cache_control(m.content)})
            break
        return request.override(system_message=sys_msg, messages=messages)

    def wrap_model_call(self, request, handler):
        return handler(self._mark(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._mark(request))


def _has_text(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    return any(isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip() for b in content or [])


def _with_cache_control(content: Any) -> list[dict]:
    """Content as blocks with one cache_control marker on the last non-empty text block."""
    blocks: list[dict] = [{"type": "text", "text": content}] if isinstance(content, str) else [dict(b) if isinstance(b, dict) else {"type": "text", "text": str(b)} for b in content]
    for b in blocks:
        b.pop("cache_control", None)
    for b in reversed(blocks):
        if b.get("type") == "text" and str(b.get("text", "")).strip():
            b["cache_control"] = {"type": "ephemeral"}
            break
    return blocks


def is_dynamic(msg: BaseMessage) -> bool:
    return bool(msg.additional_kwargs.get("appbuilder_dynamic"))
