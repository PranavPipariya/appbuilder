"""Escalation (brief §6.9, addendum A#1 fix oscillation).

Watches every verifier run the orchestrator makes. Escalates to the user, with the conflict
spelled out, when:
- the same check fails 3 times while the code keeps changing (3 real attempts),
- a check regresses twice (fixing one thing keeps breaking it: oscillation), or
- the builder flagged a ledger conflict.
The user chooses: change the requirement, defer it, or keep trying. The builder never rewrites
a check to get past it.
"""

from __future__ import annotations

import json
from collections import defaultdict

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import interrupt

from .checks import retire_checks
from .ledger import Ledger
from .workspace import Project


class Escalation(AgentMiddleware):
    def __init__(self, project: Project, ledger: Ledger, *, attempts: int = 3) -> None:
        super().__init__()
        self.project, self.ledger, self.attempts = project, ledger, attempts
        self.fails: dict[str, int] = defaultdict(int)
        self.history: dict[str, list[str]] = defaultdict(list)
        self.last_ws: str | None = None
        self.escalated_conflicts: set[str] = set()
        self.events: list[dict] = []
        self.pending: dict | None = None

    @property
    def name(self) -> str:
        return "Escalation"

    def reset(self) -> None:
        self.fails.clear(); self.history.clear(); self.last_ws = None

    def _report(self) -> dict | None:
        p = self.project.harness / "runs" / "latest_run_report.json"
        return json.loads(p.read_text()) if p.exists() else None

    def observe(self) -> dict | None:
        """Update counters from the latest run report; return an escalation payload if one is due."""
        rep = self._report()
        if rep is None:
            return None
        if rep.get("workspace_hash") == self.last_ws:
            return None  # same code verified again: not a new attempt
        self.last_ws = rep.get("workspace_hash")
        checks = [*rep.get("checks", []), *rep.get("hidden_checks", [])]
        checks = [c for c in checks if c["status"] in ("pass", "fail", "error")]  # a test that didn't run isn't an attempt
        for c in checks:  # record the whole run first, then judge it
            cid, ok = c["id"], c["status"] == "pass"
            self.history[cid].append("P" if ok else "F")
            self.fails[cid] = 0 if ok else self.fails[cid] + 1
        for c in checks:
            cid, hist = c["id"], self.history[c["id"]]
            if self.fails[cid] >= self.attempts:
                return self._payload("attempts", c, f"{cid} failed {self.fails[cid]} times in a row while the code kept changing.")
            if "".join(hist).count("PF") >= 2:
                fixed = [k for k, h in self.history.items() if k != cid and len(h) >= 2 and h[-1] == "P" and h[-2] == "F"]
                return self._payload("oscillation", c, f"{cid} keeps regressing: fixing {', '.join(fixed) or 'another check'} breaks it again.")
        for e in self.ledger.by_status("approved"):
            if e.conflicts and e.id not in self.escalated_conflicts:
                self.escalated_conflicts.add(e.id)
                return {"type": "escalation", "reason": "conflict", "ledger_id": e.id, "statement": e.statement,
                        "check": None, "symptom": None, "message": " | ".join(e.conflicts)}
        return None

    def _payload(self, reason: str, check: dict, message: str) -> dict:
        lid = check.get("ledger_id")
        entry = self.ledger.entries.get(lid) if lid else None
        return {"type": "escalation", "reason": reason, "ledger_id": lid, "statement": entry.statement if entry else None,
                "check": check["id"], "symptom": check.get("symptom"), "message": message}

    def apply(self, payload: dict, answer: object) -> str:
        lid = payload.get("ledger_id")
        action = answer.get("action") if isinstance(answer, dict) else "keep"
        self.events.append({**payload, "action": action})
        if action == "change" and lid and isinstance(answer, dict) and answer.get("statement"):
            old = self.ledger.correct(lid, answer["statement"], reason=f"changed after escalation ({payload['reason']})")
            retire_checks(self.project.harness, old)
            if self.ledger.entries[lid].conflicts:
                self.ledger.resolve_conflicts(lid, "requirement changed by the user")
            self.reset()
            return (f"[Harness] The user changed requirement {lid} to: {answer['statement']}. Its old checks were retired and "
                    "new ones get written (re-authored) for the new wording (by `verifier_author` if that subagent exists, otherwise by the "
                    "tester during the next verification). Build the change, then verify again.")
        if action == "defer" and lid:
            self.ledger.set_status(lid, "deferred", by="user", reason=f"deferred after escalation ({payload['reason']})")
            self.reset()
            return f"[Harness] The user deferred {lid}. Stub it honestly and visibly; don't keep trying to make its checks pass."
        if payload.get("check"):
            self.fails[payload["check"]] = 0
        return "[Harness] The user said to keep trying. Re-read the failing evidence and change approach; don't edit checks."

    def _after(self, request, result):
        tc = request.tool_call
        if tc["name"] != "task" or (tc.get("args") or {}).get("subagent_type") != "verifier":
            return result
        payload = self.observe()
        if payload is not None:
            # Ask in before_model, not here: an interrupt inside the tool wrapper would replay the
            # whole verifier subagent on resume.
            self.pending = payload
            if isinstance(result, ToolMessage) and isinstance(result.content, str):
                result.content += "\n\n[Harness] Escalating to the user before any further fixes."
        return result

    def _ask(self):
        payload = getattr(self, "pending", None)
        if payload is None:
            return None
        answer = interrupt(payload)
        self.pending = None
        return {"messages": [HumanMessage(content=self.apply(payload, answer))]}

    def before_model(self, state, runtime):
        return self._ask()

    async def abefore_model(self, state, runtime):
        return self._ask()

    def wrap_tool_call(self, request, handler):
        return self._after(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        return self._after(request, await handler(request))
