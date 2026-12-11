"""LangChain BaseChatModel backed by a persistent `codex app-server --stdio` JSON-RPC bridge.

Instead of spawning a cold `codex exec` subprocess per turn (~6–12s overhead), this module
keeps ONE warm `codex app-server --stdio` process alive for the entire Python session and
multiplexes concurrent LangGraph / DeepAgents calls over JSON-RPC 2.0 (~2s/call, $0 API spend).

Usage: set any role's model to `codex/<model-slug>` (e.g. `codex/gpt-6.2-sol`, `codex/gpt-6-luna`).
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import queue
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from .codex_builder import find_codex

_EMPTY_CWD = Path(tempfile.gettempdir()) / "appbuilder_codex_llm_empty"

_TOOL_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "content": {"type": "string"},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "args_json": {"type": "string"},
                },
                "required": ["name", "args_json"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["content", "tool_calls"],
    "additionalProperties": False,
}


class _CodexAppServerBridge:
    """Thread-safe persistent JSON-RPC 2.0 client for `codex app-server --stdio`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._turns: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._reader: threading.Thread | None = None
        atexit.register(self.close)

    def _ensure_started(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            _EMPTY_CWD.mkdir(parents=True, exist_ok=True)
            codex = find_codex()
            self._proc = subprocess.Popen(
                [codex, "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                cwd=str(_EMPTY_CWD),
                env=os.environ.copy(),
            )
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()

        # JSON-RPC handshake
        self._request("initialize", {"clientInfo": {"name": "appbuilder", "version": "1.0.0"}}, timeout=30)
        self._notify("initialized")

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            line = raw.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in msg and "method" not in msg:
                q = self._pending.pop(msg["id"], None)
                if q is not None:
                    q.put(msg)
            elif "method" in msg:
                params = msg.get("params") or {}
                tid = params.get("threadId") or (params.get("thread") or {}).get("id")
                if tid and tid in self._turns:
                    self._turns[tid].put(msg)
        # Wake any waiters on unexpected EOF
        err = {"error": {"message": "codex app-server exited unexpectedly"}}
        for q in list(self._pending.values()):
            q.put(err)
        self._pending.clear()
        for q in list(self._turns.values()):
            q.put({"method": "turn/error", "params": err})

    def _send_raw(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("codex app-server is not running")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_raw(msg)

    def _request(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        with self._lock:
            self._req_id += 1
            rid = self._req_id
            self._pending[rid] = q
        self._send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            resp = q.get(timeout=timeout)
        except queue.Empty:
            self._pending.pop(rid, None)
            raise TimeoutError(f"codex app-server `{method}` timed out after {timeout}s") from None
        if "error" in resp:
            raise RuntimeError(f"codex app-server `{method}` error: {resp['error']}")
        return resp.get("result") or {}

    def run_turn(
        self,
        *,
        model: str,
        prompt: str,
        effort: str = "low",
        output_schema: dict[str, Any] | None = None,
        timeout_s: int = 90,
    ) -> tuple[str, dict[str, Any]]:
        self._ensure_started()
        t_res = self._request(
            "thread/start",
            {
                "model": model,
                "cwd": str(_EMPTY_CWD),
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
            },
            timeout=30,
        )
        tid = t_res["thread"]["id"]
        ev_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._turns[tid] = ev_q
        try:
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "model": model,
                "effort": effort,
                "approvalPolicy": "never",
                "input": [{"type": "text", "text": prompt}],
            }
            if output_schema is not None:
                turn_params["outputSchema"] = output_schema
            self._request("turn/start", turn_params, timeout=30)

            chunks: list[str] = []
            final_text = ""
            usage: dict[str, Any] = {}
            deadline = asyncio.get_event_loop().time() if False else None  # noqa: F841
            import time
            end_at = time.monotonic() + timeout_s

            while True:
                rem = end_at - time.monotonic()
                if rem <= 0:
                    try:
                        self._notify("turn/interrupt", {"threadId": tid})
                    except Exception:
                        pass
                    raise TimeoutError(f"codex app-server turn timed out after {timeout_s}s")
                try:
                    ev = ev_q.get(timeout=min(rem, 1.0))
                except queue.Empty:
                    continue
                method = ev.get("method", "")
                params = ev.get("params") or {}
                if method == "item/agentMessage/delta":
                    delta = params.get("delta") or ""
                    if delta:
                        chunks.append(delta)
                elif method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") in ("agentMessage", "agent_message"):
                        txt = (item.get("text") or "").strip()
                        if txt:
                            final_text = txt
                elif method == "turn/completed":
                    usage = params.get("usage") or (params.get("turn") or {}).get("usage") or {}
                    break
                elif method == "turn/error":
                    raise RuntimeError(str(params.get("error") or "codex app-server error"))

            return (final_text or "".join(chunks).strip()), usage
        finally:
            self._turns.pop(tid, None)

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None


_BRIDGE = _CodexAppServerBridge()


def _render_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image_url":
                    parts.append("[image omitted]")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    return str(content)


def _format_messages(
    messages: list[BaseMessage],
    tools: list[dict[str, Any]],
    tool_choice: Any = None,
) -> str:
    sections: list[str] = [
        "## Runtime Mode (CRITICAL)\n"
        "You are serving as the LLM brain for an external agent harness.\n"
        "- Do NOT run your own built-in shell/filesystem tools.\n"
        "- The external tools listed below ARE live and callable: whenever you want to use any of them "
        "(such as `task`, `look`, `try_check`, `explore`, etc.), simply emit them in the JSON `tool_calls` array "
        "and the harness will execute them and return the result to you. Never claim a listed external tool is unavailable."
    ]

    if tools:
        tool_lines: list[str] = []
        for t in tools:
            fn = t.get("function") or t
            name = fn.get("name", "")
            desc = (fn.get("description") or "").strip()
            params = json.dumps(fn.get("parameters") or {"type": "object", "properties": {}}, ensure_ascii=False)
            tool_lines.append(f"### Tool `{name}`\nDescription: {desc}\nParameters JSON Schema: {params}")
        choice_note = ""
        if isinstance(tool_choice, str) and tool_choice not in ("auto", "none"):
            if tool_choice in ("any", "required"):
                choice_note = "\n- You MUST emit at least one tool call in `tool_calls`."
            else:
                choice_note = f"\n- You MUST call the tool `{tool_choice}` in `tool_calls`."
        elif isinstance(tool_choice, dict):
            fn_name = (tool_choice.get("function") or {}).get("name") or tool_choice.get("name")
            if fn_name:
                choice_note = f"\n- You MUST call the tool `{fn_name}` in `tool_calls`."

        sections.append(
            "## External Tools Available (return via JSON `tool_calls` array)\n"
            "Do NOT execute anything yourself. To invoke any of these tools, return a JSON object with:\n"
            '- `"content"`: short assistant text (or `""` when calling tools)\n'
            '- `"tool_calls"`: array of `{"name": "<tool_name>", "args_json": "<valid JSON object string>"}`\n'
            "If you do not need to call a tool, return `\"tool_calls\": []` and put your final reply in `\"content\"`."
            + choice_note
            + "\n\n"
            + "\n\n".join(tool_lines)
        )

    convo: list[str] = ["## Conversation Transcript"]
    for msg in messages:
        if isinstance(msg, SystemMessage):
            convo.append(f"[SYSTEM]\n{_render_content(msg.content)}")
        elif isinstance(msg, HumanMessage):
            convo.append(f"[USER]\n{_render_content(msg.content)}")
        elif isinstance(msg, AIMessage):
            body = _render_content(msg.content)
            tcs = getattr(msg, "tool_calls", None) or []
            if tcs:
                tc_txt = json.dumps([{"id": tc.get("id"), "name": tc.get("name"), "args": tc.get("args")} for tc in tcs], ensure_ascii=False)
                convo.append(f"[ASSISTANT]\n{body}\nTool calls made: {tc_txt}".strip())
            else:
                convo.append(f"[ASSISTANT]\n{body}")
        elif isinstance(msg, ToolMessage):
            tname = getattr(msg, "name", "") or ""
            tcid = getattr(msg, "tool_call_id", "") or ""
            convo.append(f"[TOOL RESULT name={tname} id={tcid}]\n{_render_content(msg.content)}")
        else:
            convo.append(f"[{msg.type.upper()}]\n{_render_content(msg.content)}")

    sections.append("\n\n".join(convo))
    return "\n\n".join(sections)


def _build_ai_message(raw_text: str, usage: dict[str, Any], model_name: str, has_tools: bool) -> AIMessage:
    in_tok = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
    out_tok = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
    cached_tok = int(usage.get("cached_input_tokens") or usage.get("cachedInputTokens") or 0)
    usage_meta = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "input_token_details": {"cache_read": cached_tok},
    }
    resp_meta = {
        "model_name": f"codex/{model_name}",
        "token_usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "cost": 0.0,
        },
    }

    if not has_tools:
        return AIMessage(content=raw_text, usage_metadata=usage_meta, response_metadata=resp_meta)

    content = ""
    tool_calls: list[dict[str, Any]] = []
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            content = str(parsed.get("content") or "")
            for tc in parsed.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "").strip()
                if not name:
                    continue
                args_raw = tc.get("args_json", "{}")
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                    if not isinstance(args, dict):
                        args = {"value": args}
                except Exception:
                    args = {}
                tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:16]}",
                    "name": name,
                    "args": args,
                    "type": "tool_call",
                })
        else:
            content = raw_text
    except Exception:
        content = raw_text

    return AIMessage(
        content=content,
        tool_calls=tool_calls,
        usage_metadata=usage_meta,
        response_metadata=resp_meta,
    )


class ChatCodex(BaseChatModel):
    """LangChain BaseChatModel backed by a persistent `codex app-server --stdio` bridge ($0 API spend)."""

    model_name: str = "gpt-6.2-sol"
    reasoning_effort: str = "low"
    timeout_s: int = 90
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)
    tool_choice: Any = None

    @property
    def _llm_type(self) -> str:
        return "codex-app-server"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": f"codex/{self.model_name}", "reasoning_effort": self.reasoning_effort}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable | BaseTool],
        *,
        tool_choice: str | dict | bool | None = None,
        **kwargs: Any,
    ) -> Runnable[Any, AIMessage]:
        formatted = [convert_to_openai_tool(t) for t in tools]
        return self.model_copy(update={"bound_tools": formatted, "tool_choice": tool_choice})

    def _call_bridge(self, messages: list[BaseMessage]) -> ChatResult:
        has_tools = bool(self.bound_tools)
        prompt = _format_messages(messages, self.bound_tools, self.tool_choice)
        raw_text, usage = _BRIDGE.run_turn(
            model=self.model_name,
            prompt=prompt,
            effort=self.reasoning_effort,
            output_schema=_TOOL_OUTPUT_SCHEMA if has_tools else None,
            timeout_s=self.timeout_s,
        )
        msg = _build_ai_message(raw_text, usage, self.model_name, has_tools)
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._call_bridge(messages)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return await asyncio.to_thread(self._call_bridge, messages)
