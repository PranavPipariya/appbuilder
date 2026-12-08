"""Power-feature kits (Phase 9): switched on only when the approved ledger asks for them.

Enabling a kit records it in the project meta (compose profiles + env follow from that),
appends its guide (code pattern, rules, verification recipe) to the project memory that the
builder and the check author read, and reports what changed. Detection is deliberately
conservative: a kit turns on only for approved/done entries whose wording names the feature.
"""

from __future__ import annotations

import re

from .config import TEMPLATE_DIR
from .ledger import Ledger
from .workspace import Project

KIT_RULES: dict[str, re.Pattern] = {
    "uploads": re.compile(r"\b(upload\w*|attach(ment)?s?|photo\w*|avatar\w*|image file|files?\b.*\b(store|share|attach))", re.I),
    "email": re.compile(r"\b(e-?mail(s|ed|ing)?\b.*\b(send|sent|invite|digest|notif|confirm|reset|verify)|(send|sent|invite|digest|notif\w*|confirm\w*|reset)\b.*\be-?mail)", re.I),
    # Background work, not everyday wording: "tick habits off every day" is not a scheduled job (F52).
    "jobs": re.compile(r"\b(background (job|task|process|work)\w*|cron|scheduled? (job|task|email|report|send)\w*|queue\w*|retr(y|ies)|"
                       r"(send|run|generate|process|sync|clean|email|notify)\w*\b[^.]{0,40}\b(daily|weekly|nightly|hourly|every (day|week|hour|morning|night|monday))|"
                       r"(daily|weekly|nightly|monthly) (reminder|digest|summary|report|email)\w*|reminder (email|notification|message)s?|"
                       r"(sent|send|runs?|goes out) (at|every) \d{1,2} ?(am|pm)|every (monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b[^.]{0,40}\b(gets?|sends?|receives?|digest|email))\b", re.I),
    "realtime": re.compile(r"\b(real-?time|live update\w*|instantly|without (a )?refresh\w*|see (each other|changes) (live|immediately)|presence)\b", re.I),
    "payments": re.compile(r"\b(pay(ment|s|ing)?|checkout|subscription\w*|stripe|purchase\w*|billing|charge\w*|premium)\b", re.I),
}
KITS_WITH_PROFILE = {"uploads", "email", "payments"}


def detect(ledger: Ledger) -> set[str]:
    kits: set[str] = set()
    for e in ledger.by_status("approved", "done"):
        text = f"{e.title} {e.statement}"
        kits |= {k for k, rx in KIT_RULES.items() if rx.search(text)}
    return kits


def enable(project: Project, ledger: Ledger, *, third_party: bool = False) -> list[str]:
    """Switch on any kits the ledger now needs. Returns the newly enabled kits."""
    wanted = detect(ledger) | ({"third_party"} if third_party else set())
    current = set(project.meta.get("kits", []))
    new = sorted(wanted - current)
    if not new:
        return []
    project.update_meta(kits=sorted(current | wanted))
    mem = project.harness / "memory" / "AGENTS.md"
    mem.parent.mkdir(parents=True, exist_ok=True)
    text = mem.read_text() if mem.exists() else "# Project memory\n"
    for kit in new:
        guide = (TEMPLATE_DIR / "kits" / kit / "GUIDE.md").read_text()
        if f"## Kit: {kit}" not in text and guide.splitlines()[0] not in text:
            text += "\n\n" + guide
    mem.write_text(text)
    return new


def compose_env(project: Project) -> dict[str, str]:
    kits = set(project.meta.get("kits", []))
    env = {"COMPOSE_PROFILES": ",".join(sorted(kits & KITS_WITH_PROFILE))}
    if "jobs" in kits:
        env["WORKFLOW_TARGET_WORLD"] = "@workflow/world-postgres"
    if "uploads" in kits:
        env["S3_PORT"] = str(project.meta.get("s3_port", int(project.meta["port"]) + 5333))
    return env
