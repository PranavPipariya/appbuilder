"""The intent ledger (brief §5.3): the harness-owned record of what the user wants.

- Changed only through typed operations; every change is appended to `events.jsonl`
  first, then the snapshot `ledger.json` is rewritten. On load the snapshot must equal
  a replay of the events, so an out-of-band edit is detected (principle 1).
- Agents get a restricted tool set: propose, amend, flag a conflict, link a check.
  Approve / reject / defer-by-user / done are harness-only, driven by the plan card
  (the user) and the gate (verification).
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .trace import is_dynamic

Source = Literal["stated", "inferred", "default", "expanded"]
Status = Literal["proposed", "approved", "deferred", "rejected", "done"]
Reversibility = Literal["reversible", "irreversible"]
Category = Literal["feature", "behavior", "privacy", "data", "auth", "design", "operational", "constraint", "assumption"]

AGENT_ACTORS = ("intent", "orchestrator", "builder", "verifier", "reviewer", "explorer")
HARNESS_ACTORS = ("user", "gate", "harness")


class HistoryItem(BaseModel):
    turn: int
    change: str
    by: str


class Entry(BaseModel):
    id: str
    title: str
    statement: str
    category: Category = "feature"
    source: Source
    status: Status = "proposed"
    reversibility: Reversibility = "reversible"
    confidence: float = Field(default=0.8, ge=0, le=1)
    introduced_turn: int = 0
    acceptance: list[str] = Field(default_factory=list)
    negative: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    deferred_reason: str | None = None
    history: list[HistoryItem] = Field(default_factory=list)

    @property
    def checks(self) -> list[str]:
        return self.acceptance + self.negative


def core_ids(ledger: "Ledger") -> list[str]:
    """The requirements worth proving with a check: what the user asked for, explicitly opted into (extras,
    'like X' reference features, irreversible choices), plus one privacy requirement. Defaults and assumptions
    (empty states, validation copy, layout) and the design direction are details: built, shown in the plan,
    never separately proven (F95)."""
    live = [e for e in ledger.entries.values() if e.status in ("approved", "done")]
    import re
    is_priv = lambda e: e.category == "privacy" or bool(re.search(r"(?i)\bprivate\b|\bprivacy\b|only (i|me) can see|another user", f"{e.title} {e.statement[:200]}"))
    is_core = lambda e: (
        e.category not in ("design", "assumption", "operational")
        and (
            e.source in ("stated", "expanded")
            or (e.source == "inferred" and e.category == "feature")
            or e.reversibility == "irreversible"
        )
    )
    core = [e.id for e in live if is_core(e) and not is_priv(e)]
    privacy = sorted((e for e in live if is_priv(e) and e.category not in ("design",)), key=lambda e: e.source != "stated")
    if privacy:
        core.append(privacy[0].id)            # exactly one privacy proof, the user's own wording first (F106: counted twice)
    return sorted(core, key=lambda i: int(i.split("-")[1]) if i.split("-")[-1].isdigit() else 0)


class LedgerError(ValueError):
    pass


class Ledger:
    """Event-sourced ledger stored under `<harness>/intent/`."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.entries: dict[str, Entry] = {}
        self.version = 0
        self.turn = 0
        self._load()

    # ---- persistence
    @property
    def events_path(self) -> Path:
        return self.dir / "events.jsonl"

    @property
    def snapshot_path(self) -> Path:
        return self.dir / "ledger.json"

    def _load(self) -> None:
        if self.events_path.exists():
            for line in self.events_path.read_text().splitlines():
                if line.strip():
                    self._apply(json.loads(line))
        if self.snapshot_path.exists():
            on_disk = json.loads(self.snapshot_path.read_text())
            if on_disk != self._snapshot():
                raise LedgerError(
                    "ledger.json doesn't match a replay of events.jsonl: it was edited outside the harness. "
                    "The event log is authoritative; delete ledger.json to rebuild it."
                )

    def _snapshot(self) -> dict[str, Any]:
        return {"version": self.version, "turn": self.turn,
                "entries": [e.model_dump() for e in sorted(self.entries.values(), key=lambda e: _id_key(e.id))]}

    def _commit(self, event: dict[str, Any]) -> None:
        event = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "v": self.version + 1, **event}
        with self._lock:
            self._apply(event)  # validate by applying first; raises on invalid events
            with open(self.events_path, "a") as f:
                f.write(json.dumps(event) + "\n")
            tmp = self.snapshot_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._snapshot(), indent=2))
            tmp.replace(self.snapshot_path)

    def _apply(self, ev: dict[str, Any]) -> None:
        op, by = ev["op"], ev.get("by", "harness")
        turn = ev.get("turn", self.turn)
        if op == "turn":
            self.turn = ev["turn"]
        elif op == "propose":
            e = Entry.model_validate({**ev["entry"], "status": "proposed", "introduced_turn": turn})
            if e.id in self.entries:
                raise LedgerError(f"{e.id} already exists")
            e.history.append(HistoryItem(turn=turn, change=f"proposed ({e.source})", by=by))
            self.entries[e.id] = e
        else:
            e = self._get(ev["id"])
            if op == "status":
                e.status = ev["status"]
                e.deferred_reason = ev.get("reason") if ev["status"] == "deferred" else None
                e.history.append(HistoryItem(turn=turn, change=f"{ev['status']}: {ev.get('reason') or ''}".strip(": "), by=by))
            elif op == "amend":
                for k in ("statement", "title", "reversibility", "category", "confidence"):
                    if ev.get(k) is not None:
                        setattr(e, k, ev[k])
                e.history.append(HistoryItem(turn=turn, change=ev["reason"], by=by))
            elif op == "conflict":
                e.conflicts.append(ev["conflict"])
                e.history.append(HistoryItem(turn=turn, change=f"conflict flagged: {ev['conflict']}", by=by))
            elif op == "resolve_conflicts":
                e.conflicts.clear()
                e.history.append(HistoryItem(turn=turn, change=f"conflicts resolved: {ev['reason']}", by=by))
            elif op == "link_check":
                target = e.negative if ev.get("negative") else e.acceptance
                if ev["check_id"] not in target:
                    target.append(ev["check_id"])
            elif op == "unlink_check":
                for lst in (e.acceptance, e.negative):
                    if ev["check_id"] in lst:
                        lst.remove(ev["check_id"])
            else:
                raise LedgerError(f"unknown op {op}")
        self.version = ev.get("v", self.version + 1)

    def _get(self, entry_id: str) -> Entry:
        if entry_id not in self.entries:
            raise LedgerError(f"no ledger entry {entry_id}; existing: {', '.join(self.entries) or 'none'}")
        return self.entries[entry_id]

    def next_id(self) -> str:
        n = max((_id_key(i) for i in self.entries), default=0) + 1
        return f"I-{n:02d}"

    # ---- operations (all go through _commit)
    def start_turn(self, turn: int) -> None:
        self._commit({"op": "turn", "turn": turn, "by": "harness"})

    def propose(self, *, title: str, statement: str, source: Source, category: Category = "feature",
                reversibility: Reversibility = "reversible", confidence: float = 0.8, by: str = "intent") -> str:
        entry_id = self.next_id()
        self._commit({"op": "propose", "by": by, "entry": {
            "id": entry_id, "title": title, "statement": statement, "source": source, "category": category,
            "reversibility": reversibility, "confidence": confidence}})
        return entry_id

    def amend(self, entry_id: str, *, reason: str, by: str, statement: str | None = None, title: str | None = None,
              reversibility: Reversibility | None = None, category: Category | None = None, confidence: float | None = None) -> None:
        e = self._get(entry_id)
        if by in AGENT_ACTORS and e.status in ("approved", "done"):
            raise LedgerError(f"{entry_id} is {e.status}; an agent can't change it. Propose a new entry describing the change "
                              "and flag a conflict on this one; the user decides.")
        self._commit({"op": "amend", "id": entry_id, "by": by, "reason": reason, "statement": statement, "title": title,
                      "reversibility": reversibility, "category": category, "confidence": confidence})

    def set_status(self, entry_id: str, status: Status, *, by: str, reason: str | None = None) -> None:
        e = self._get(entry_id)
        if by in AGENT_ACTORS:
            # Agents may only defer (with a reason, e.g. a missing API key). Approval, rejection
            # and done come from the user (plan card) or the gate (verification).
            if status != "deferred" or not reason:
                raise LedgerError(f"agents can't set status {status!r}; only the user (plan card) or the gate can")
        if status == "done" and by != "gate":
            raise LedgerError("only the verification gate marks entries done")
        if status == "approved" and by != "user" and not (by == "harness" and e.source == "stated"):
            raise LedgerError("only the user approves entries (stated requirements are approved with the plan)")
        self._commit({"op": "status", "id": entry_id, "status": status, "by": by, "reason": reason})

    def flag_conflict(self, entry_id: str, conflict: str, *, by: str) -> None:
        self._commit({"op": "conflict", "id": entry_id, "conflict": conflict, "by": by})

    def resolve_conflicts(self, entry_id: str, reason: str, *, by: str = "user") -> None:
        self._commit({"op": "resolve_conflicts", "id": entry_id, "reason": reason, "by": by})

    def unlink_check(self, entry_id: str, check_id: str, *, by: str = "harness") -> None:
        self._get(entry_id)
        self._commit({"op": "unlink_check", "id": entry_id, "check_id": check_id, "by": by})

    def correct(self, entry_id: str, statement: str, *, reason: str) -> list[str]:
        """A user correction (brief §5.8): update the entry, reopen it if done, and detach its
        checks so the verifier re-authors them for the corrected behavior. Returns old check ids."""
        e = self._get(entry_id)
        old = list(e.checks)
        self.amend(entry_id, statement=statement, reason=f"user corrected: {reason}", by="user")
        if e.status == "done":
            self.set_status(entry_id, "approved", by="user", reason="reopened by correction")
        for cid in old:
            self.unlink_check(entry_id, cid)
        return old

    def link_check(self, entry_id: str, check_id: str, *, negative: bool = False, by: str = "verifier") -> None:
        self._get(entry_id)
        self._commit({"op": "link_check", "id": entry_id, "check_id": check_id, "negative": negative, "by": by})

    # ---- views
    def by_status(self, *statuses: Status) -> list[Entry]:
        return [e for e in sorted(self.entries.values(), key=lambda e: _id_key(e.id)) if e.status in statuses]

    def gaps(self) -> list[Entry]:
        """Approved entries with no check: shown as verification gaps (brief §5.3)."""
        return [e for e in self.by_status("approved") if not e.checks]

    def render(self, *, include_rejected: bool = False, gap_label: str = "VERIFICATION GAPS (approved, no check yet)") -> str:
        """Compact rendering injected into every model call (LedgerInjection)."""
        lines = [f"<intent_ledger version={self.version} turn={self.turn}>"]
        groups: list[tuple[str, list[Entry]]] = [
            ("APPROVED (build exactly these)", self.by_status("approved")),
            ("DONE (verified; protect from regressions)", self.by_status("done")),
            ("PROPOSED (not approved; do not build)", self.by_status("proposed")),
            ("DEFERRED (stub honestly and label it; do not fake)", self.by_status("deferred")),
        ]
        if include_rejected:
            groups.append(("REJECTED (must not be built)", self.by_status("rejected")))
        for label, entries in groups:
            if not entries:
                continue
            lines.append(f"{label}:")
            for e in entries:
                checks = f" checks={','.join(e.checks)}" if e.checks else (" checks=NONE" if e.status == "approved" else "")
                extra = f" reason={e.deferred_reason}" if e.deferred_reason else ""
                conflicts = f" CONFLICTS={' | '.join(e.conflicts)}" if e.conflicts else ""
                lines.append(f"  {e.id} [{e.category}/{e.source}/{e.reversibility}] {e.title}: {e.statement}{checks}{extra}{conflicts}")
        if gaps := self.gaps():
            lines.append(f"{gap_label}: {', '.join(e.id for e in gaps)}")
        lines.append("</intent_ledger>")
        return "\n".join(lines)

    def summary(self) -> str:
        counts = {s: len(self.by_status(s)) for s in ("approved", "done", "proposed", "deferred")}
        return " ".join(f"{v} {k}" for k, v in counts.items() if v) or "empty"


def _id_key(entry_id: str) -> int:
    try:
        return int(entry_id.split("-")[1])
    except (IndexError, ValueError):
        return 0


# ---- agent-facing typed tools (no free editing of the file, ever)

class _Propose(BaseModel):
    title: str = Field(description="Short name, e.g. 'Streak resets after a missed day'")
    statement: str = Field(description="Testable statement, ideally Given/When/Then with concrete data")
    source: Source = Field(description="stated = the user said it; inferred = obvious from context; default = a sensible default you chose; expanded = an extra the user didn't ask for")
    category: Category = "feature"
    reversibility: Reversibility = Field(default="reversible", description="irreversible = data model, tenancy/sharing, auth, payments, deploy target, destructive migrations")
    confidence: float = Field(default=0.8, ge=0, le=1)


class _Amend(BaseModel):
    id: str
    reason: str = Field(description="Why it changed, e.g. 'user corrected: reset at local midnight, not UTC'")
    statement: str | None = None
    title: str | None = None


class _Conflict(BaseModel):
    id: str
    conflict: str = Field(description="The conflict spelled out: 'The spec says X; doing that conflicts with Y'")


class _Defer(BaseModel):
    id: str
    reason: str = Field(description="Why it can't be built now, e.g. 'no Stripe test key provided'")


class _Link(BaseModel):
    id: str
    check_id: str
    negative: bool = False


def ledger_tools(ledger: Ledger, actor: str, *, allow: tuple[str, ...]) -> list[StructuredTool]:
    """Typed ledger tools for one agent role. `allow` picks from: view, propose, amend, conflict, defer, link."""

    def view() -> str:
        """The current intent ledger."""
        return ledger.render(include_rejected=True)

    def propose(**kw) -> str:
        return f"proposed {ledger.propose(**kw, by=actor)}"

    def amend(id: str, reason: str, statement: str | None = None, title: str | None = None) -> str:
        ledger.amend(id, reason=reason, statement=statement, title=title, by=actor)
        return f"amended {id}"

    def conflict(id: str, conflict: str) -> str:
        ledger.flag_conflict(id, conflict, by=actor)
        return f"conflict recorded on {id}; the user decides"

    def defer(id: str, reason: str) -> str:
        ledger.set_status(id, "deferred", by=actor, reason=reason)
        return f"deferred {id}"

    def link(id: str, check_id: str, negative: bool = False) -> str:
        ledger.link_check(id, check_id, negative=negative, by=actor)
        return f"linked {check_id} to {id}"

    specs = {
        "view": (view, None, "ledger_view", "Show the current intent ledger."),
        "propose": (propose, _Propose, "ledger_propose", "Add a proposed ledger entry. It is NOT approved until the user approves it."),
        "amend": (amend, _Amend, "ledger_amend", "Change a proposed entry's wording, with the reason. Approved entries can't be changed by agents."),
        "conflict": (conflict, _Conflict, "ledger_flag_conflict", "Record that an entry conflicts with another requirement or with reality. Never work around a conflict silently."),
        "defer": (defer, _Defer, "ledger_defer", "Defer an entry that can't be built now (e.g. a missing API key). Deferred work is stubbed honestly and shown to the user."),
        "link": (link, _Link, "ledger_link_check", "Attach a check id to an entry (negative=true for must-not-happen checks)."),
    }
    tools = []
    for key in allow:
        fn, schema, name, desc = specs[key]
        tools.append(StructuredTool.from_function(func=fn, name=name, description=desc, args_schema=schema) if schema
                     else StructuredTool.from_function(func=fn, name=name, description=desc))
    return tools


class LedgerInjection(AgentMiddleware):
    """Injects the current intent ledger as a trailing dynamic message on every model call.

    Placed as a trailing HumanMessage tagged with `appbuilder_dynamic=True` (never appended
    to the system prompt) so the cached prefix and conversation history survive ledger
    changes (A#10), and the ledger survives summarization (A#8).
    """

    def __init__(
        self,
        ledger: Ledger,
        *,
        contract_path: Path | None = None,
        extra: Callable[[], str] | None = None,
        gap_label: str | None = None,
    ) -> None:
        super().__init__()
        self.ledger = ledger
        self.contract_path = contract_path
        self.extra = extra
        self.gap_label = gap_label

    @property
    def name(self) -> str:
        return "LedgerInjection"

    def _message(self) -> HumanMessage:
        parts = [self.ledger.render(**({"gap_label": self.gap_label} if self.gap_label else {}))]
        if self.contract_path and self.contract_path.is_file():
            text = self.contract_path.read_text().strip()
            if text:
                clipped = text if len(text) <= 4000 else text[:4000] + "\n… (read /acceptance/contract.json for the full contract)"
                parts.append(f"<ui_contract path=\"/acceptance/contract.json\">\n{clipped}\n</ui_contract>")
        if self.extra:
            if chunk := self.extra().strip():
                parts.append(chunk)
        return HumanMessage(content="\n\n".join(parts), additional_kwargs={"appbuilder_dynamic": True})

    def _inject(self, request):
        msgs = [m for m in request.messages if not is_dynamic(m)]
        msgs.append(self._message())
        return request.override(messages=msgs)

    def wrap_model_call(self, request, handler):
        return handler(self._inject(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._inject(request))
