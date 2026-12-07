"""Operation journal for side effects (addendum A#19).

Every side-effecting deploy operation (provision, preview deploy, migration, production deploy,
DNS, teardown) is written with an idempotency key BEFORE it runs, then marked done or failed.
On resume: a done key returns its recorded result instead of running again (never deploy twice);
a started-but-unfinished key is reconciled against the provider before anything new happens;
previews that were created and never torn down are listed for cleanup (never leak a preview).
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


@dataclass
class JournalEntry:
    key: str
    op: str
    status: str               # started | done | failed | reconciled
    params: dict
    result: Any = None
    error: str | None = None
    ts: str = ""


class Uncertain(RuntimeError):
    """An operation started earlier and never finished; reconcile it before going on."""

    def __init__(self, entry: JournalEntry) -> None:
        super().__init__(f"operation {entry.op} ({entry.key}) started at {entry.ts} and never finished")
        self.entry = entry


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]

    def latest(self) -> dict[str, JournalEntry]:
        out: dict[str, JournalEntry] = {}
        for r in self._rows():
            out[r["key"]] = JournalEntry(**r)
        return out

    def _append(self, e: JournalEntry) -> None:
        e.ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock, open(self.path, "a") as f:
            f.write(json.dumps(e.__dict__, default=str) + "\n")

    def run(self, key: str, op: str, params: dict, fn: Callable[[], Any], *,
            reconcile: Callable[[JournalEntry], Any] | None = None) -> Any:
        prior = self.latest().get(key)
        if prior is not None and prior.status in ("done", "reconciled"):
            return prior.result                                   # idempotent replay: never run twice
        if prior is not None and prior.status == "started":
            if reconcile is None:
                raise Uncertain(prior)
            result = reconcile(prior)                             # ask the provider what actually happened
            if result is not None:
                self._append(JournalEntry(key=key, op=op, status="reconciled", params=params, result=result))
                return result
        self._append(JournalEntry(key=key, op=op, status="started", params=params))
        try:
            result = fn()
        except Exception as e:
            self._append(JournalEntry(key=key, op=op, status="failed", params=params, error=f"{type(e).__name__}: {e}"))
            raise
        self._append(JournalEntry(key=key, op=op, status="done", params=params, result=result))
        return result

    def open_previews(self) -> list[JournalEntry]:
        """Previews deployed and not torn down."""
        latest = self.latest()
        up = {k: e for k, e in latest.items() if e.op == "deploy_preview" and e.status in ("done", "reconciled")}
        down = {e.params.get("preview_key") for e in latest.values() if e.op == "teardown_preview" and e.status == "done"}
        return [e for k, e in up.items() if k not in down]
