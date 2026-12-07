"""Secret redaction (A#21). Values never appear in tool output, traces, logs or the UI;
names stay visible.
"""

from __future__ import annotations

import re
import threading
from typing import Any

_PATTERNS = [
    re.compile(r"sk-or-v1-[A-Za-z0-9]{20,}"),       # OpenRouter
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),      # Anthropic
    re.compile(r"sk_(live|test)_[A-Za-z0-9]{16,}"),  # Stripe secret
    re.compile(r"rk_(live|test)_[A-Za-z0-9]{16,}"),  # Stripe restricted
    re.compile(r"whsec_[A-Za-z0-9]{16,}"),          # Stripe webhook
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),            # GitHub
    re.compile(r"(?i)(postgres(?:ql)?://[^:\s/]+:)([^@\s]{6,})(@)"),  # DB URL passwords
]


class Redactor:
    """Replaces known secret values and well-known key shapes with a marker."""

    def __init__(self) -> None:
        self._known: dict[str, str] = {}
        self._lock = threading.Lock()

    def add(self, name: str, value: str | None) -> None:
        if value and len(value) >= 6:
            with self._lock:
                self._known[value] = name

    def text(self, s: str) -> str:
        if not s:
            return s
        for value, name in sorted(self._known.items(), key=lambda kv: -len(kv[0])):
            if value in s:
                s = s.replace(value, f"[redacted:{name}]")
        for pat in _PATTERNS:
            if pat.groups == 3:
                s = pat.sub(lambda m: m.group(1) + "[redacted]" + m.group(3), s)
            else:
                s = pat.sub("[redacted]", s)
        return s

    def any(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, dict):
            return {k: self.any(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return type(obj)(self.any(v) for v in obj)
        return obj


REDACTOR = Redactor()
