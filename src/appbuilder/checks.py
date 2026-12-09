"""Check management, hashing, stub/Potemkin scanning, and the deterministic verification runner
(Phase 4, brief §6.1–6.5, §6.8, addendum A#9, Phase 0 findings F9–F15).

- Checks live under `.harness/acceptance/*.spec.ts` (+ frozen `contract.json`) and optionally
  `.harness/hidden/*.spec.ts` (Phase 7). `template.spec.ts` is NEVER an acceptance check.
- Hashes live in `.harness/acceptance/hashes.json` (harness-owned) and are verified before
  every verification run and every DoneGate check.
- `VerificationRunner` runs the full deterministic pipeline (static, boot/runtime + F10 URL
  secret check + Potemkin probes, Playwright e2e + data round-trip + negative + regression,
  static stub & template-leftover scan), saves full evidence under `.harness/runs/<run>/verify/`,
  and returns a compact shaped `RunReport` (A#9).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .config import clean_env, write_json
from .guards import git_workspace_hash
from .ledger import core_ids, Ledger
from .redact import REDACTOR
from .sandbox import shape
from .stack import Stack, _run
from .supervise import BootResult, boot_gate, discover_routes

HASHES_FILENAME = "hashes.json"
CONTRACT_FILENAME = "contract.json"
TEMPLATE_SPEC_NAME = "template.spec.ts"

CHECK_ID_RE = re.compile(r"\b((?:AC|I|BL|EX|UT)-\d+[a-z]?(?:-[a-z0-9]+)?)\b")
_TEST_CALL_RE = re.compile(r"""\btest(?:\.(?:only|skip|fixme))?\s*\(\s*(['"`])(.*?)\1""", re.DOTALL)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# ------------------------------------------------------------------ schemas

class HashVerificationResult(BaseModel):
    ok: bool
    manifest_exists: bool
    mismatches: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    unexpected: list[str] = Field(default_factory=list)

    def summary(self) -> str:
        if self.ok:
            return "hashes verified"
        if not self.manifest_exists:
            return "hash manifest missing (.harness/acceptance/hashes.json not recorded yet)"
        parts: list[str] = []
        if self.mismatches:
            parts.append(f"modified: {', '.join(self.mismatches)}")
        if self.missing:
            parts.append(f"missing: {', '.join(self.missing)}")
        if self.unexpected:
            parts.append(f"unrecorded: {', '.join(self.unexpected)}")
        return "hash mismatch (" + "; ".join(parts) + ")"


class HashMismatchError(RuntimeError):
    """Raised when acceptance/hidden checks or contract.json fail hash verification."""


class CheckResult(BaseModel):
    id: str
    ledger_id: str | None = None
    status: Literal["pass", "fail", "skipped", "error"]
    kind: Literal["behavioral", "state", "negative", "unknown"] = "behavioral"
    title: str = ""
    symptom: str | None = None
    evidence_path: str | None = None
    hidden: bool = False


HIDDEN_SUFFIX = re.compile(r"-h\d+$")


def hidden_base(check_id: str) -> str:
    """AC-01a-h1 → AC-01a (the visible check a hidden variant shadows)."""
    return HIDDEN_SUFFIX.sub("", check_id)


def symptom_only(c: "CheckResult", ledger_map: dict[str, str]) -> "CheckResult":
    """Hidden failures reach the builder as a symptom only: no script, no data, no evidence (brief §6.3)."""
    base = hidden_base(c.id)
    msg = None
    if c.status != "pass":
        msg = f"hidden variant of {base} failed: {c.title or 'same behavior with different data'}"
    return c.model_copy(update={"hidden": True, "symptom": msg, "evidence_path": None,
                                "ledger_id": c.ledger_id or ledger_map.get(base)})


class LayerResult(BaseModel):
    ok: bool
    summary: str
    log_path: str | None = None


class StubFinding(BaseModel):
    file: str
    line: int
    kind: Literal["template_leftover", "todo_fixme", "not_implemented", "mock_import", "console_only_handler"]
    message: str

    def format(self) -> str:
        return f"{self.file}:{self.line} [{self.kind}] {self.message}"


class RunReport(BaseModel):
    run_id: str
    git_sha: str
    workspace_hash: str
    hashes_ok: bool
    hash_detail: str = ""
    static_ok: bool
    static: dict[str, LayerResult] = Field(default_factory=dict)
    boot_ok: bool
    boot_summary: str = ""
    routes: list[tuple[str, int | str]] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    failed_requests: list[str] = Field(default_factory=list)
    url_secret_leaks: list[str] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    hidden_checks: list[CheckResult] = Field(default_factory=list)
    hidden_ok: bool = True
    regression_ok: bool = False
    missing_ledger_checks: list[str] = Field(default_factory=list)
    stub_scan_ok: bool = True
    stub_findings: list[str] = Field(default_factory=list)
    potemkin_ok: bool = True
    potemkin_findings: list[str] = Field(default_factory=list)
    duration_s: float = 0.0
    evidence_dir: str = ""
    quick: bool = False   # a fast re-check of only the previously failing checks; never passes the gate

    @property
    def overall_ok(self) -> bool:
        return (
            not self.quick
            and self.hashes_ok
            and self.static_ok
            and self.boot_ok
            and self.regression_ok
            and self.hidden_ok
            and not self.missing_ledger_checks
            and self.stub_scan_ok
            and self.potemkin_ok
        )

    def format_for_agent(self) -> str:
        """Compact shaped summary for the verifier subagent (A#9 — never raw Playwright dumps)."""
        passed = sum(1 for c in self.checks if c.status == "pass")
        total = len(self.checks)
        lines = [
            f"Verification RunReport (run={self.run_id}, git_sha={self.git_sha}, "
            f"workspace_hash={self.workspace_hash}, duration={self.duration_s:.1f}s)",
            f"overall: {'PASS' if self.overall_ok else 'FAIL'}",
            *([("QUICK RE-CHECK: only the checks that failed last time were rerun, on the dev server; they still "
                "fail, so the full clean verification was skipped. Fix these, then verify again.")] if self.quick else []),
            f"hashes_ok: {self.hashes_ok} ({self.hash_detail})",
            f"static_ok: {self.static_ok}",
        ]
        for name, lr in self.static.items():
            mark = "PASS" if lr.ok else "FAIL"
            log = f" [{lr.log_path}]" if lr.log_path else ""
            lines.append(f"  static.{name}: {mark} — {lr.summary}{log}")
        lines.append(f"boot_ok: {self.boot_ok} ({self.boot_summary})")
        if self.console_errors:
            lines.append("  console_errors: " + " | ".join(self.console_errors[:5]))
        if self.page_errors:
            lines.append("  page_errors: " + " | ".join(self.page_errors[:5]))
        if self.failed_requests:
            lines.append("  failed_requests: " + " | ".join(self.failed_requests[:5]))
        if self.url_secret_leaks:
            lines.append("  url_secret_leaks: " + " | ".join(self.url_secret_leaks[:5]))
        lines.append(f"regression_ok: {self.regression_ok} (checks {passed}/{total})")
        for c in self.checks:
            mark = "✓" if c.status == "pass" else "✗"
            led = f" [{c.ledger_id}]" if c.ledger_id else ""
            sym = f" — {c.symptom}" if c.symptom else ""
            ev = f" ({c.evidence_path})" if c.evidence_path else ""
            lines.append(f"  {mark} {c.id}{led} ({c.kind}) {c.title}{sym}{ev}")
        if self.hidden_checks:
            hp = sum(1 for c in self.hidden_checks if c.status == "pass")
            lines.append(f"hidden_ok: {self.hidden_ok} (hidden variants {hp}/{len(self.hidden_checks)}; symptoms only)")
            for c in self.hidden_checks:
                if c.status != "pass":
                    lines.append(f"  ✗ {c.symptom}")
        if self.missing_ledger_checks:
            lines.append(f"missing_ledger_checks: {', '.join(self.missing_ledger_checks)} — no check yet. The verifier's "
                         "tester writes these on the next verification; nobody else writes tests (F60). Call `verifier` "
                         "again; only call `builder` for app code that a check or layer above shows is broken.")
        lines.append(f"stub_scan_ok: {self.stub_scan_ok} ({len(self.stub_findings)} findings)")
        for sf in self.stub_findings[:10]:
            lines.append(f"  stub: {sf}")
        if len(self.stub_findings) > 10:
            lines.append(f"  … {len(self.stub_findings) - 10} more stub findings")
        lines.append(f"potemkin_ok: {self.potemkin_ok} ({len(self.potemkin_findings)} findings)")
        for pf in self.potemkin_findings[:10]:
            lines.append(f"  potemkin: {pf}")
        lines.append(f"evidence_dir: {self.evidence_dir}")
        return REDACTOR.text("\n".join(lines))


# ------------------------------------------------------------------ check discovery & hashing

def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def list_spec_files(directory: Path) -> list[Path]:
    """All `*.spec.ts` files in `directory`, sorted by relative path, excluding template.spec.ts."""
    if not directory.exists():
        return []
    return sorted(
        (p for p in directory.rglob("*.spec.ts") if p.is_file() and p.name != TEMPLATE_SPEC_NAME),
        key=lambda p: p.relative_to(directory).as_posix(),
    )


def validate_check_id(check_id: str) -> bool:
    return bool(re.fullmatch(r"(?:AC|I)-\d+[a-z]?(?:-[a-z0-9]+)?", check_id.strip()))


def extract_check_ids_from_spec(spec_text: str) -> list[str]:
    """Extract check IDs referenced in Playwright `test(...)` titles."""
    found: list[str] = []
    for m in _TEST_CALL_RE.finditer(spec_text):
        title = m.group(2)
        for cid in CHECK_ID_RE.findall(title):
            if cid not in found:
                found.append(cid)
    return found


def extract_all_spec_check_ids(acceptance_dir: Path) -> dict[str, str]:
    """Return `{check_id: relative_spec_path}` across all visible acceptance specs."""
    out: dict[str, str] = {}
    for spec in list_spec_files(acceptance_dir):
        rel = spec.relative_to(acceptance_dir).as_posix()
        for cid in extract_check_ids_from_spec(spec.read_text(errors="replace")):
            out[cid] = rel
    return out


ENTRY_CHECK_RE = re.compile(r"^(I-\d+)(?:[a-z]\d*)?$")


def autolink_checks(ledger: Ledger, acceptance_dir: Path) -> list[str]:
    """Harness repair: a check titled with a ledger entry id (`[I-01] …`, `[I-01n] …`) belongs to that
    entry. Link any that the author didn't, so a correct app can pass the gate. Returns linked ids."""
    linked: list[str] = []
    texts = {spec: spec.read_text(errors="replace") for spec in list_spec_files(acceptance_dir)}
    for cid in extract_all_spec_check_ids(acceptance_dir):
        m = ENTRY_CHECK_RE.match(cid)
        if not m:
            continue
        entry = ledger.entries.get(m.group(1))
        if entry is None or entry.status not in ("approved", "done") or cid in entry.checks:
            continue
        line = next((l for t in texts.values() for l in t.splitlines() if f"[{cid}]" in l), "")
        negative = cid.endswith("n") or "negative" in line.lower()
        ledger.link_check(entry.id, cid, negative=negative, by="harness")
        linked.append(cid)
    return linked


def compute_check_hashes(harness_dir: Path) -> dict[str, Any]:
    """Compute SHA-256 hashes over `contract.json`, visible acceptance specs, and hidden specs."""
    acc_dir = harness_dir / "acceptance"
    hid_dir = harness_dir / "hidden"
    contract: dict[str, str] = {}
    contract_path = acc_dir / CONTRACT_FILENAME
    if contract_path.is_file():
        contract[CONTRACT_FILENAME] = _sha256_file(contract_path)
    acceptance = {
        p.relative_to(acc_dir).as_posix(): _sha256_file(p)
        for p in list_spec_files(acc_dir)
    }
    hidden = {
        p.relative_to(hid_dir).as_posix(): _sha256_file(p)
        for p in list_spec_files(hid_dir)
    }
    return {
        "version": 1,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "contract": contract,
        "acceptance": acceptance,
        "hidden": hidden,
    }


def hashes_path(harness_dir: Path) -> Path:
    return harness_dir / "acceptance" / HASHES_FILENAME


def record_hashes(harness_dir: Path) -> dict[str, Any]:
    """Compute and freeze `.harness/acceptance/hashes.json`."""
    manifest = compute_check_hashes(harness_dir)
    write_json(hashes_path(harness_dir), manifest)
    return manifest


def verify_hashes(harness_dir: Path) -> HashVerificationResult:
    """Verify contract.json, visible specs, and hidden specs against `.harness/acceptance/hashes.json`."""
    hp = hashes_path(harness_dir)
    if not hp.is_file():
        return HashVerificationResult(ok=False, manifest_exists=False)
    try:
        recorded = json.loads(hp.read_text())
    except (json.JSONDecodeError, OSError):
        return HashVerificationResult(ok=False, manifest_exists=True, mismatches=[HASHES_FILENAME])

    current = compute_check_hashes(harness_dir)
    mismatches: list[str] = []
    missing: list[str] = []
    unexpected: list[str] = []

    for section in ("contract", "acceptance", "hidden"):
        rec_map: dict[str, str] = recorded.get(section) or {}
        cur_map: dict[str, str] = current.get(section) or {}
        for rel, digest in rec_map.items():
            label = f"{section}/{rel}"
            if rel not in cur_map:
                missing.append(label)
            elif cur_map[rel] != digest:
                mismatches.append(label)
        for rel in cur_map:
            if rel not in rec_map:
                unexpected.append(f"{section}/{rel}")

    ok = not (mismatches or missing or unexpected)
    return HashVerificationResult(
        ok=ok,
        manifest_exists=True,
        mismatches=sorted(mismatches),
        missing=sorted(missing),
        unexpected=sorted(unexpected),
    )


def assert_hashes_valid(harness_dir: Path) -> HashVerificationResult:
    """Verify check hashes and fail loudly if tampered with or missing."""
    res = verify_hashes(harness_dir)
    if not res.ok:
        raise HashMismatchError(res.summary())
    return res


def check_ledger_coverage(
    ledger: Ledger,
    acceptance_dir: Path,
    *,
    include_done: bool = False,
) -> list[str]:
    """Return ledger entry IDs (approved, non-deferred) missing ≥1 linked visible check in specs."""
    statuses = ("approved", "done") if include_done else ("approved",)
    spec_ids = extract_all_spec_check_ids(acceptance_dir)
    has_specs = bool(list_spec_files(acceptance_dir))
    missing: list[str] = []
    for entry in ledger.by_status(*statuses):
        linked = entry.checks
        if not linked:
            missing.append(entry.id)
            continue
        if not has_specs:
            missing.append(entry.id)
            continue
        # If specs use check IDs in titles, require at least one linked check to exist in specs.
        if spec_ids and not any(cid in spec_ids for cid in linked):
            missing.append(entry.id)
    return missing


# ------------------------------------------------------------------ static stub & template scanner (§6.5)

_TODO_RE = re.compile(r"(?://|/\*|\*)\s*\b(TODO|FIXME)\b", re.IGNORECASE)
_NOT_IMPL_RE = re.compile(r"\bNotImplemented(?:Error)?\b|throw\s+new\s+Error\s*\(\s*['\"`][^'\"`]*not\s+implemented", re.IGNORECASE)
_TEMPLATE_MARKER_RE = re.compile(r"\bTEMPLATE\s+(?:EXAMPLE|PLACEHOLDER)\b")
_MOCK_IMPORT_RE = re.compile(
    r"""(?:import\s+.*?\s+from|require\s*\()\s*['"`]((?:[^'"`]*/)?(?:__mocks__|mocks?|fixtures?|fakes?|stubs?)(?:[-_/.][^'"`]*)?)['"`]""",
    re.IGNORECASE,
)
_MOCK_CONST_RE = re.compile(r"\b(?:MOCK_DATA|FAKE_DATA|DUMMY_DATA|MOCK_ITEMS|HARDCODED_DATA)\b")
_CONSOLE_ONLY_HANDLER_RE = re.compile(
    r"""\bon[A-Z][A-Za-z]+\s*=\s*\{\s*(?:async\s*)?\([^)]*\)\s*=>\s*(?:\{\s*(?:console\.(?:log|warn|info|debug)\([^)]*\)\s*;?\s*)?\}|console\.(?:log|warn|info|debug)\([^)]*\))\s*\}""",
    re.DOTALL,
)
_FN_CONSOLE_ONLY_RE = re.compile(
    r"""(?:async\s+)?function\s+(?:handle|on)[A-Z][A-Za-z0-9_]*\s*\([^)]*\)\s*\{\s*(?:console\.(?:log|warn|info|debug)\([^)]*\)\s*;?\s*)?\}""",
    re.DOTALL,
)
_ARROW_CONSOLE_ONLY_RE = re.compile(
    r"""(?:const|let)\s+(?:handle|on)[A-Z][A-Za-z0-9_]*\s*=\s*(?:async\s*)?\([^)]*\)\s*=>\s*(?:\{\s*(?:console\.(?:log|warn|info|debug)\([^)]*\)\s*;?\s*)?\}|console\.(?:log|warn|info|debug)\([^)]*\))""",
    re.DOTALL,
)


def _ledger_wants_notes(ledger: Ledger) -> bool:
    for e in ledger.by_status("approved", "done"):
        text = f"{e.title} {e.statement}".lower()
        if re.search(r"\bnotes?\b", text):
            return True
    return False


def _deferred_context(ledger: Ledger) -> tuple[bool, set[str]]:
    deferred = ledger.by_status("deferred")
    if not deferred:
        return False, set()
    words: set[str] = set()
    for e in deferred:
        for w in re.findall(r"[a-z0-9_-]{3,}", f"{e.id} {e.title} {e.statement}".lower()):
            if w not in {"the", "and", "for", "from", "with", "that", "this", "into", "not"}:
                words.add(w)
    return True, words


def _is_deferred_line(lines: list[str], idx: int, has_deferred: bool, deferred_words: set[str]) -> bool:
    """True when the line or its immediate context explicitly marks a deferred ledger stub."""
    if not has_deferred:
        return False
    window = "\n".join(lines[max(0, idx - 3) : min(len(lines), idx + 3)]).lower()
    if "deferred" in window or "coming soon" in window:
        return True
    if deferred_words and sum(1 for w in deferred_words if w in window) >= 2:
        return True
    return False


def scan_stubs(app_dir: Path, ledger: Ledger) -> list[StubFinding]:
    """Static scan of `app/src/` for TODO/FIXME, NotImplemented, mock imports, console-only
    handlers, and unrequested template leftovers (§6.5), allowing stubs tied to `deferred` entries.
    """
    src_root = app_dir / "src"
    if not src_root.exists():
        return []
    findings: list[StubFinding] = []
    wants_notes = _ledger_wants_notes(ledger)
    has_deferred, deferred_words = _deferred_context(ledger)

    # 1. Check for unrequested template `notes` scaffolding files
    if not wants_notes:
        for rel in (
            "src/app/notes/page.tsx",
            "src/app/api/notes/route.ts",
            "src/server/notes.ts",
        ):
            if (app_dir / rel).is_file():
                findings.append(
                    StubFinding(
                        file=rel,
                        line=1,
                        kind="template_leftover",
                        message="template `notes` scaffolding left behind (not requested in approved ledger)",
                    )
                )

    for path in sorted(src_root.rglob("*")):
        if not path.is_file() or path.suffix not in (".ts", ".tsx", ".js", ".jsx"):
            continue
        if any(part in path.name for part in (".test.", ".spec.")):
            continue
        rel = path.relative_to(app_dir).as_posix()
        text = path.read_text(errors="replace")
        lines = text.splitlines()

        # Check template `note` table leftover in schema.ts
        if rel == "src/db/schema.ts" and not wants_notes:
            for idx, line in enumerate(lines):
                if re.search(r"""export\s+const\s+note\s*=\s*pgTable\s*\(\s*['"]note['"]""", line):
                    findings.append(
                        StubFinding(
                            file=rel,
                            line=idx + 1,
                            kind="template_leftover",
                            message="template `note` table still present in schema.ts (not requested in approved ledger)",
                        )
                    )

        for idx, line in enumerate(lines):
            if _TEMPLATE_MARKER_RE.search(line):
                findings.append(
                    StubFinding(
                        file=rel,
                        line=idx + 1,
                        kind="template_leftover",
                        message=f"template marker still present: {line.strip()[:100]}",
                    )
                )
            if _TODO_RE.search(line) and not _is_deferred_line(lines, idx, has_deferred, deferred_words):
                findings.append(
                    StubFinding(
                        file=rel,
                        line=idx + 1,
                        kind="todo_fixme",
                        message=line.strip()[:120],
                    )
                )
            if _NOT_IMPL_RE.search(line) and not _is_deferred_line(lines, idx, has_deferred, deferred_words):
                findings.append(
                    StubFinding(
                        file=rel,
                        line=idx + 1,
                        kind="not_implemented",
                        message=line.strip()[:120],
                    )
                )
            if (_MOCK_IMPORT_RE.search(line) or _MOCK_CONST_RE.search(line)) and not _is_deferred_line(
                lines, idx, has_deferred, deferred_words
            ):
                findings.append(
                    StubFinding(
                        file=rel,
                        line=idx + 1,
                        kind="mock_import",
                        message=line.strip()[:120],
                    )
                )

        # Single-line or multi-line console.log-only / empty event handlers
        seen_handler_lines: set[int] = set()
        for pat in (_CONSOLE_ONLY_HANDLER_RE, _FN_CONSOLE_ONLY_RE, _ARROW_CONSOLE_ONLY_RE):
            for m in pat.finditer(text):
                line_no = text[: m.start()].count("\n") + 1
                if line_no in seen_handler_lines:
                    continue
                if not _is_deferred_line(lines, line_no - 1, has_deferred, deferred_words):
                    seen_handler_lines.add(line_no)
                    findings.append(
                        StubFinding(
                            file=rel,
                            line=line_no,
                            kind="console_only_handler",
                            message=" ".join(m.group(0).split())[:120],
                        )
                    )

    return findings


# ------------------------------------------------------------------ browser runtime & Potemkin probe (F10, §6.1, §6.5)

_RUNTIME_PROBE_MJS = r"""
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const { chromium } = require("@playwright/test");

const routes = JSON.parse(process.argv[2] || "[]");
const baseURL = process.env.APP_URL || "http://web:3000";
const SECRET_PARAM_RE = /(?:^|[?&#])(?:password|passwd|pwd|secret|token|api_?key|access_token|better_auth_secret)=([^&#]+)/i;
const KEY_PREFIX_RE = /sk-or-v1-|sk_live_|sk_test_/i;

function checkUrlSecret(u) {
  if (!u) return null;
  if (SECRET_PARAM_RE.test(u) || KEY_PREFIX_RE.test(u)) {
    return u.replace(/([?&#](?:password|passwd|pwd|secret|token|api_?key|access_token|better_auth_secret)=)[^&#]+/gi, "$1[REDACTED]");
  }
  return null;
}

(async () => {
  const browser = await chromium.launch();
  const report = {
    routes: [],
    console_errors: [],
    page_errors: [],
    failed_requests: [],
    url_secret_leaks: [],
    potemkin_findings: [],
  };

  try {
    for (const route of routes) {
      const ctx = await browser.newContext({ baseURL });
      const page = await ctx.newPage();
      const routeConsole = [];
      const routePageErr = [];
      const routeFailedReq = [];
      const routeLeaks = [];
      const networkUrls = [];

      page.on("console", (msg) => {
        if (msg.type() === "error") {
          routeConsole.push(`${route}: ${msg.text().slice(0, 240)}`);
        }
      });
      page.on("pageerror", (err) => {
        routePageErr.push(`${route}: ${String(err.message || err).slice(0, 240)}`);
      });
      page.on("response", (res) => {
        const st = res.status();
        const u = res.url();
        networkUrls.push(`${st} ${u}`);
        if (st >= 400 && !u.endsWith("/favicon.ico")) {
          routeFailedReq.push(`${route}: HTTP ${st} ${u.replace(baseURL, "")}`);
        }
      });
      page.on("requestfailed", (req) => {
        const errText = req.failure()?.errorText || "requestfailed";
        const u = req.url();
        if (errText === "net::ERR_ABORTED" || u.endsWith("/favicon.ico")) return;
        routeFailedReq.push(`${route}: ${errText} ${u.replace(baseURL, "")}`);
      });
      page.on("request", (req) => {
        const leak = checkUrlSecret(req.url());
        if (leak) routeLeaks.push(`${route}: secret in request URL ${leak}`);
      });
      page.on("framenavigated", (frame) => {
        const leak = checkUrlSecret(frame.url());
        if (leak) routeLeaks.push(`${route}: secret in navigated URL ${leak}`);
      });

      let status = null;
      let finalUrl = "";
      let bodyLen = 0;
      try {
        const res = await page.goto(route, { waitUntil: "domcontentloaded", timeout: 25000 });
        status = res ? res.status() : null;
        await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
        await page.waitForTimeout(250);
        finalUrl = page.url();
        const leak = checkUrlSecret(finalUrl);
        if (leak) routeLeaks.push(`${route}: secret in final URL ${leak}`);
        bodyLen = await page.evaluate(() => (document.body?.innerText || "").trim().length);
        if (bodyLen === 0) {
          report.potemkin_findings.push(`${route}: rendered empty body`);
        }

        // Potemkin probe 1: dead anchor placeholders (# or javascript:void)
        const deadLinks = await page.evaluate(() => {
          const out = [];
          for (const a of document.querySelectorAll("a[href]")) {
            const href = (a.getAttribute("href") || "").trim();
            const testid = a.getAttribute("data-testid") || "";
            if (testid.startsWith("deferred")) continue;
            if (href === "#" || href.toLowerCase().startsWith("javascript:")) {
              out.push((a.textContent || "").trim().slice(0, 40) || testid || href);
            }
          }
          return out;
        });
        for (const dl of deadLinks) {
          report.potemkin_findings.push(`${route}: dead link placeholder (${dl})`);
        }

        // Potemkin probe 2: standalone non-submit buttons outside forms
        const candidateBtns = await page.evaluate(() => {
          const out = [];
          const btns = Array.from(document.querySelectorAll('button:not([disabled]), [role="button"]'));
          for (let i = 0; i < btns.length; i++) {
            const el = btns[i];
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;
            const testid = el.getAttribute("data-testid") || "";
            const txt = (el.textContent || "").trim();
            if (testid.startsWith("deferred") || /deferred|coming soon|sign out|log ?out/i.test(txt)) continue;
            const inForm = Boolean(el.closest("form"));
            const btype = (el.getAttribute("type") || "").toLowerCase();
            if (inForm && (btype === "" || btype === "submit")) continue;
            el.setAttribute("data-ab-probe-idx", String(i));
            out.push({ idx: i, label: (txt || testid || `button#${i}`).slice(0, 40) });
          }
          return out.slice(0, 15);
        });

        for (const b of candidateBtns) {
          const sel = `[data-ab-probe-idx="${b.idx}"]`;
          const loc = page.locator(sel).first();
          if ((await loc.count()) === 0) continue;
          const beforeUrl = page.url();
          const beforeHtml = await page.evaluate(() => document.body.innerHTML);
          const beforeNet = networkUrls.length;
          try {
            await loc.click({ timeout: 2000 });
            await page.waitForTimeout(300);
          } catch {
            continue;
          }
          const afterUrl = page.url();
          const afterHtml = await page.evaluate(() => document.body.innerHTML);
          const afterNet = networkUrls.length;
          if (afterUrl === beforeUrl && afterHtml === beforeHtml && afterNet === beforeNet) {
            report.potemkin_findings.push(`${route}: clicking button "${b.label}" had no observable effect (no URL, DOM, or network change)`);
          }
          if (afterUrl !== beforeUrl) {
            await page.goto(route, { waitUntil: "domcontentloaded", timeout: 15000 }).catch(() => {});
          }
        }
      } catch (e) {
        routePageErr.push(`${route}: navigation error ${String(e.message || e).slice(0, 200)}`);
      } finally {
        await ctx.close();
      }

      report.routes.push({ route, status, finalUrl: finalUrl.replace(baseURL, ""), bodyLen });
      report.console_errors.push(...routeConsole);
      report.page_errors.push(...routePageErr);
      report.failed_requests.push(...routeFailedReq);
      report.url_secret_leaks.push(...routeLeaks);
    }
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(report));
})();
"""


# ------------------------------------------------------------------ Playwright report parser

def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _clean_symptom(error_obj: dict[str, Any] | None) -> str:
    if not error_obj:
        return "assertion failed"
    msg = _strip_ansi(str(error_obj.get("message") or error_obj.get("value") or ""))
    lines = [l.strip() for l in msg.splitlines() if l.strip()]
    if not lines:
        return "assertion failed"
    # Keep up to 3 concise lines (often: Locator + Expected + Received)
    picked = [l for l in lines if not l.startswith("at ")][:3]
    return REDACTOR.text(" | ".join(picked))[:320]


def _ledger_map(ledger: Ledger) -> tuple[dict[str, str], set[str]]:
    """Return ({check_id: ledger_id}, set_of_negative_check_ids)."""
    mapping: dict[str, str] = {}
    negatives: set[str] = set()
    for entry in ledger.entries.values():
        for cid in entry.acceptance:
            mapping[cid] = entry.id
        for cid in entry.negative:
            mapping[cid] = entry.id
            negatives.add(cid)
    return mapping, negatives


def _infer_kind(check_id: str, title: str, negatives: set[str]) -> Literal["behavioral", "state", "negative", "unknown"]:
    if check_id in negatives or check_id.endswith("n") or "negative" in title.lower():
        return "negative"
    if any(k in title.lower() for k in ("round-trip", "db", "database", "persist", "reload")):
        return "state"
    return "behavioral"


def parse_playwright_report(
    report: dict[str, Any],
    ledger: Ledger,
    *,
    evidence_virtual_prefix: str,
) -> list[CheckResult]:
    """Parse Playwright JSON reporter output into compact shaped `CheckResult` rows."""
    cid_to_ledger, negatives = _ledger_map(ledger)
    results: list[CheckResult] = []
    idx = 0

    def walk_suite(suite: dict[str, Any], file_hint: str = "") -> None:
        nonlocal idx
        fname = suite.get("file") or file_hint
        for spec in suite.get("specs") or []:
            title = str(spec.get("title") or "").strip()
            for t in spec.get("tests") or []:
                idx += 1
                matches = CHECK_ID_RE.findall(title)
                if matches:
                    linked_match = next((x for x in matches if x in cid_to_ledger), None)
                    ac_match = next((x for x in matches if x.startswith("AC-")), None)
                    cid = linked_match or ac_match or matches[0]
                else:
                    cid = f"{Path(fname).stem or 'check'}-{idx:02d}"
                clean_title = CHECK_ID_RE.sub("", title).strip(" []:-–—") or title
                runs = t.get("results") or []
                last = runs[-1] if runs else {}
                raw_status = str(last.get("status") or t.get("status") or "")
                if not runs or raw_status in ("skipped", "interrupted"):
                    # Never ran (e.g. after an earlier failure in its group): it proves nothing either way.
                    status: Literal["pass", "fail", "skipped", "error"] = "skipped"
                elif raw_status in ("passed", "expected"):
                    status = "pass"
                elif raw_status in ("failed", "timedOut", "unexpected"):
                    status = "fail"
                else:
                    status = "error"

                symptom: str | None = None
                if status in ("fail", "error"):
                    err = last.get("error") or ((last.get("errors") or [None])[0])
                    symptom = _clean_symptom(err)
                    # A timeout's own message says only "Test timeout of 90000ms exceeded"; the element it was
                    # waiting for is in the other errors' call logs. The builder needs that line (F66).
                    waits = [m.group(0) for e in (last.get("errors") or []) for m in
                             [re.search(r"waiting for [^\n]{0,160}", _strip_ansi(str((e or {}).get("message") or "")))] if m]
                    if waits and waits[0] not in symptom:
                        symptom = REDACTOR.text(f"{symptom} | {waits[0]}")[:480]

                evidence_path: str | None = None
                attachments = last.get("attachments") or []
                # Prefer screenshot or trace on failure
                for preferred in ("trace", "screenshot"):
                    att = next((a for a in attachments if a.get("name") == preferred and a.get("path")), None)
                    if att:
                        raw_p = str(att["path"])
                        if "/runner/results/" in raw_p:
                            rel = raw_p.split("/runner/results/", 1)[-1]
                        elif "results/" in raw_p:
                            rel = raw_p.split("results/", 1)[-1]
                        else:
                            rel = Path(raw_p).name
                        evidence_path = f"{evidence_virtual_prefix}/{rel}"
                        break
                if not evidence_path and status in ("fail", "error"):
                    evidence_path = f"{evidence_virtual_prefix}/report.json"

                results.append(
                    CheckResult(
                        id=cid,
                        ledger_id=cid_to_ledger.get(cid),
                        status=status,
                        kind=_infer_kind(cid, title, negatives),
                        title=clean_title[:120],
                        symptom=symptom,
                        evidence_path=evidence_path,
                    )
                )
        for child in suite.get("suites") or []:
            walk_suite(child, fname)

    for top in report.get("suites") or []:
        walk_suite(top)
    return results


# ------------------------------------------------------------------ VerificationRunner

_PGTABLE_RE = re.compile(r"""\bpgTable\(\s*["'`]([A-Za-z_][\w]*)["'`]""")


def unregistered_migrations(app_dir: Path) -> list[str]:
    """SQL files drizzle-kit will never apply because they aren't in meta/_journal.json."""
    drizzle = app_dir / "drizzle"
    journal = drizzle / "meta" / "_journal.json"
    if not journal.is_file():
        return []
    try:
        tags = {e.get("tag") for e in json.loads(journal.read_text()).get("entries", [])}
    except (json.JSONDecodeError, OSError):
        return ["drizzle/meta/_journal.json is not valid JSON"]
    return [f"drizzle/{f.name} is not in the migration journal, so a fresh database never runs it"
            for f in sorted(drizzle.glob("*.sql")) if f.stem not in tags]


def schema_drift(app_dir: Path, tables_after_fresh_migrate: set[str]) -> list[str]:
    """Tables declared in src/db/*.ts that a fresh `db:migrate` doesn't create."""
    declared: set[str] = set()
    for f in (app_dir / "src" / "db").glob("*.ts"):
        declared |= set(_PGTABLE_RE.findall(f.read_text(errors="replace")))
    missing = sorted(declared - tables_after_fresh_migrate)
    return [f"table \"{t}\" is in the schema but no migration creates it" for t in missing]


def retire_checks(harness_dir: Path, check_ids: list[str]) -> list[str]:
    """Remove the spec files of tester checks that were detached from a corrected requirement, so the
    suite stops testing the old wording; re-freeze the manifest. Hand-authored AC files are shared
    between checks and stay (the gate ignores checks no requirement links to)."""
    removed: list[str] = []
    for cid in check_ids:
        if not cid.startswith("UT-"):
            continue
        for f in (harness_dir / "acceptance" / "spec" / f"{cid.lower()}.spec.ts", harness_dir / "hidden" / f"{cid.lower()}-h1.spec.ts"):
            if f.is_file():
                f.unlink()
                removed.append(f.name)
    if removed:
        record_hashes(harness_dir)
    return removed


_METHOD_RE = re.compile(r"export\s+(?:async\s+)?(?:function\s+|const\s+)(GET|POST|PUT|PATCH|DELETE)\b")
_PUBLIC_WORDS = re.compile(r"\b(without signing in|without an account|signed[- ]out|anonymous(ly)?|public(ly)?|anyone can)\b", re.I)


def api_mutations(app_dir: Path) -> list[tuple[str, str]]:
    """(method, path) for every mutating handler under src/app/api, auth routes excluded. Dynamic
    segments become a random id: a signed-out call with a made-up id must never succeed."""
    root = app_dir / "src" / "app"
    out: list[tuple[str, str]] = []
    for f in sorted((root / "api").rglob("route.ts")) if (root / "api").exists() else []:
        parts = [p for p in f.parent.relative_to(root).parts if not (p.startswith("(") and p.endswith(")"))]
        if len(parts) > 1 and parts[1] == "auth":
            continue
        path = "/" + "/".join("00000000-0000-4000-8000-000000000000" if p.startswith("[") else p for p in parts)
        for m in sorted(set(_METHOD_RE.findall(f.read_text(errors="replace"))) - {"GET"}):
            out.append((m, path))
    return out


_OPEN_API_JS = r"""
const calls = JSON.parse(process.argv[1]);
(async () => {
  const out = [];
  for (const [method, path] of calls) {
    try {
      const r = await fetch(process.env.APP_URL + path, { method, headers: { "content-type": "application/json" },
        body: "{}", redirect: "manual", signal: AbortSignal.timeout(20000) });
      out.push([method, path, r.status]);
    } catch (e) { out.push([method, path, String(e).slice(0, 80)]); }
  }
  console.log(JSON.stringify(out));
})();
"""


def _statement_key(entry) -> str:
    return hashlib.sha256(entry.statement.encode()).hexdigest()[:16]


def _load_untestable(harness: Path) -> dict[str, str]:
    p = harness / "acceptance" / "untestable.json"
    try:
        return json.loads(p.read_text()) if p.is_file() else {}
    except json.JSONDecodeError:
        return {}


def load_accepted(harness: Path) -> dict[str, str]:
    """Requirements the user accepted as built without an automated check (the tester can't reach them, e.g.
    "a streak over several calendar days"), keyed to the statement they accepted (F69)."""
    p = harness / "acceptance" / "accepted_unchecked.json"
    try:
        return json.loads(p.read_text()) if p.is_file() else {}
    except json.JSONDecodeError:
        return {}


def accept_unchecked(harness: Path, entry) -> None:
    acc = load_accepted(harness)
    acc[entry.id] = _statement_key(entry)
    write_json(harness / "acceptance" / "accepted_unchecked.json", acc)


class VerificationRunner:
    """Executes the full deterministic verification pipeline against a project's Docker stack."""

    def __init__(self, stack: Stack, ledger: Ledger, *, workers: int = 2, hidden: bool = True, test_env: bool = True) -> None:
        self.hidden = hidden
        self.test_env = test_env            # build + check a clean production copy instead of the dev server
        self.tester = None                  # (TestEnv, [Entry], run_id) -> TesterOutcome; set by the verifier wiring
        self._runner_env: dict[str, str] = {}
        self.quick_first = True             # after a failed run, recheck only what failed (seconds) before a full run
        self._last_failed: list[str] = []
        self._last_ws: str | None = None
        self._last_checks: list[CheckResult] = []
        self.progress = lambda layer, status, note="": None  # the UI hooks in here to show layers ticking off
        self.stack = stack
        self.project = stack.project
        self.ledger = ledger
        self.workers = max(1, min(int(workers), 2))

    def _env_args(self) -> list[str]:
        return [a for k, v in self._runner_env.items() for a in ("-e", f"{k}={v}")]

    # -- static layer
    def _run_in_web(self, command: str, log_file: Path, log_ref: str, *, timeout: int = 240) -> LayerResult:
        p = _run(
            ["docker", "exec", "-w", "/app", self.stack.container("web"), "bash", "-lc", command],
            check=False,
            timeout=timeout,
        )
        raw = REDACTOR.text(p.stdout + p.stderr)
        log_file.write_text(f"$ {command}\n{raw}")
        if p.returncode == 137:
            # Killed for memory: tsc next to the dev server can exceed the web container's limit. Rerun it
            # alone in a one-off container instead of reporting a type error that isn't there.
            return self._run_next_build_oneoff(log_file, log_ref, command=command, label=command)
        if p.returncode == 0:
            return LayerResult(ok=True, summary="clean", log_path=log_ref)
        shaped = shape(raw, p.returncode, log_ref, limit=600)
        first = " | ".join(l.strip() for l in shaped.splitlines()[:4] if l.strip())
        return LayerResult(ok=False, summary=first[:280], log_path=log_ref)

    def _run_next_build_oneoff(self, log_file: Path, log_ref: str, *, timeout: int = 300, command: str = "pnpm build",
                               label: str = "next build") -> LayerResult:
        """Run `next build` in a one-off container beside the dev server (Phase 0 F15).

        Mounts an anonymous `/app/.next` volume so the dev server's `next_cache` is never
        clobbered, applies strict memory/cpu/pid limits, and always removes the container.
        """
        web_c = self.stack.container("web")
        info_p = _run(["docker", "inspect", web_c], check=False, timeout=30)
        if info_p.returncode != 0:
            return LayerResult(ok=False, summary="web container missing; cannot run one-off build", log_path=log_ref)
        info = json.loads(info_p.stdout)[0]
        image = info["Config"]["Image"]
        networks = list((info.get("NetworkSettings", {}).get("Networks") or {}).keys())
        nm_mount = next((m for m in info.get("Mounts") or [] if m.get("Destination") == "/app/node_modules"), None)
        if not nm_mount or not nm_mount.get("Name"):
            return LayerResult(ok=False, summary="node_modules volume not found on web container", log_path=log_ref)

        build_name = f"{self.stack.name}-build-{uuid.uuid4().hex[:6]}"
        secrets = self.project.secrets()
        port = self.project.meta["port"]
        argv = [
            "docker", "run", "--rm",
            "--name", build_name,
            "--memory", "1200m",
            "--cpus", "4",
            "--pids-limit", "512",
        ]
        if networks:
            argv += ["--network", networks[0]]
        argv += [
            "-v", f"{self.project.app.resolve()}:/app",
            "-v", f"{nm_mount['Name']}:/app/node_modules",
            "-v", "/app/.next",
            "-w", "/app",
            "-e", "DATABASE_URL=postgres://app:app@db:5432/app",
            "-e", f"BETTER_AUTH_SECRET={secrets.get('BETTER_AUTH_SECRET', '')}",
            "-e", f"BETTER_AUTH_URL=http://localhost:{port}",
            "-e", "TRUSTED_ORIGINS=http://web:3000",
            "-e", "NEXT_TELEMETRY_DISABLED=1",
            "-e", "CI=true",
            image,
            "sh", "-c", command,
        ]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=clean_env())
            raw = REDACTOR.text(p.stdout + p.stderr)
            code = p.returncode
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            raw = REDACTOR.text(out + err + f"\n[timed out after {timeout}s]")
            code = 124
        finally:
            _run(["docker", "rm", "-f", "-v", build_name], check=False, timeout=30)

        log_file.write_text(f"$ docker run (one-off) {command}\n{raw}")
        if code == 0:
            return LayerResult(ok=True, summary=f"{label} clean (one-off container)", log_path=log_ref)
        shaped = shape(raw, code, log_ref, limit=600)
        first = " | ".join(l.strip() for l in shaped.splitlines()[:4] if l.strip())
        return LayerResult(ok=False, summary=first[:280], log_path=log_ref)

    def _run_migration_check(self, log_file: Path, log_ref: str) -> LayerResult:
        """Verify Drizzle migration integrity + clean dry-run on a scratch database + live migrate."""
        db_c = self.stack.container("db")
        web_c = self.stack.container("web")
        scratch_db = f"app_mig_{uuid.uuid4().hex[:8]}"
        chunks: list[str] = []
        drift: list[str] = []
        unregistered = unregistered_migrations(self.project.app)
        if unregistered:
            chunks.append("$ migration journal: " + "; ".join(unregistered))

        # 1. drizzle-kit check (verifies journal & snapshots)
        chk = _run(
            ["docker", "exec", "-w", "/app", web_c, "pnpm", "exec", "drizzle-kit", "check"],
            check=False,
            timeout=90,
        )
        chunks.append(f"$ pnpm exec drizzle-kit check (exit {chk.returncode})\n{chk.stdout}{chk.stderr}")

        # 2. Scratch DB dry-run: prove all migrations apply cleanly from scratch
        dry_code = 1
        _run(["docker", "exec", db_c, "psql", "-U", "app", "-d", "postgres", "-c", f'CREATE DATABASE "{scratch_db}";'], check=False, timeout=30)
        try:
            dry = _run(
                [
                    "docker", "exec", "-w", "/app",
                    "-e", f"DATABASE_URL=postgres://app:app@db:5432/{scratch_db}",
                    web_c, "pnpm", "db:migrate",
                ],
                check=False,
                timeout=120,
            )
            dry_code = dry.returncode
            chunks.append(f"$ pnpm db:migrate [scratch {scratch_db}] (exit {dry.returncode})\n{dry.stdout}{dry.stderr}")
            if dry_code == 0:
                tables = _run(["docker", "exec", db_c, "psql", "-U", "app", "-d", scratch_db, "-Atc",
                               "select table_name from information_schema.tables where table_schema = 'public'"],
                              check=False, timeout=30)
                drift = schema_drift(self.project.app, set((tables.stdout or "").split()))
                chunks.append("$ schema vs fresh migration: " + ("; ".join(drift) if drift else "every declared table exists"))
        finally:
            _run(
                ["docker", "exec", db_c, "psql", "-U", "app", "-d", "postgres", "-c", f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE);'],
                check=False,
                timeout=30,
            )

        # 3. Live DB migrate (idempotent; ensures live DB has latest schema)
        live = _run(["docker", "exec", "-w", "/app", web_c, "pnpm", "db:migrate"], check=False, timeout=120)
        chunks.append(f"$ pnpm db:migrate [live] (exit {live.returncode})\n{live.stdout}{live.stderr}")

        raw = REDACTOR.text("\n\n".join(chunks))
        log_file.write_text(raw)
        if unregistered or drift:
            # The dev database can have tables a fresh database never gets (hand-written SQL, push): the app
            # works in dev and 500s in production. Fail here, in seconds, with the fix (F54).
            what = (unregistered + drift)[0]
            return LayerResult(ok=False, summary=f"{what}. Change src/db/schema.ts and run `pnpm db:generate` "
                               "then `pnpm db:migrate`; never hand-write migration SQL"[:280], log_path=log_ref)
        ok = chk.returncode == 0 and dry_code == 0 and live.returncode == 0
        if ok:
            return LayerResult(ok=True, summary="drizzle-kit check + scratch dry-run + live migrate clean", log_path=log_ref)
        bad = [
            name
            for name, code in (("drizzle-kit check", chk.returncode), ("scratch dry-run", dry_code), ("live migrate", live.returncode))
            if code != 0
        ]
        return LayerResult(ok=False, summary=f"failed: {', '.join(bad)}", log_path=log_ref)

    # -- runtime & Potemkin browser probe
    def _run_runtime_probe(self, page_routes: list[str], verify_dir: Path) -> dict[str, Any]:
        runner_c = self.stack.container("runner")
        probe_host = verify_dir / "runtime_probe.mjs"
        probe_host.write_text(_RUNTIME_PROBE_MJS)
        _run(["docker", "cp", str(probe_host), f"{runner_c}:/runner/runtime_probe.mjs"], check=False, timeout=30)
        p = _run(
            ["docker", "exec", *self._env_args(), "-w", "/runner", runner_c, "node", "/runner/runtime_probe.mjs", json.dumps(page_routes)],
            check=False,
            timeout=240,
        )
        raw_out = (p.stdout or "").strip()
        data: dict[str, Any]
        try:
            data = json.loads(raw_out.splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            data = {
                "routes": [],
                "console_errors": [],
                "page_errors": [f"runtime probe failed (exit {p.returncode}): {REDACTOR.text((p.stderr or p.stdout)[-400:])}"],
                "failed_requests": [],
                "url_secret_leaks": [],
                "potemkin_findings": [],
            }
        write_json(verify_dir / "runtime_probe.json", data)
        return data

    def _run_open_api_sweep(self) -> tuple[list[str], list[str]]:
        """Signed-out mutations must not succeed. Returns (blocking findings, notes). A 2xx is only a note
        when an approved requirement explicitly allows signed-out use."""
        calls = api_mutations(self.project.app)
        if not calls:
            return [], []
        p = _run(["docker", "exec", *self._env_args(), self.stack.container("runner"), "node", "-e", _OPEN_API_JS, json.dumps(calls)],
                 check=False, timeout=240)
        try:
            results = json.loads((p.stdout or "").strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return [], [f"open-API sweep could not run: {REDACTOR.text((p.stderr or p.stdout or '')[-200:])}"]
        allowed = any(_PUBLIC_WORDS.search(e.statement) for e in self.ledger.by_status("approved", "done"))
        bad = [f"signed-out {m} {path} answered {code}: anyone can call it without signing in"
               for m, path, code in results if isinstance(code, int) and 200 <= code < 300]
        return ([], bad) if allowed else (bad, [])

    # -- Playwright visible regression suite
    def _run_playwright_suite(
        self,
        verify_dir: Path,
        evidence_virtual_prefix: str,
        grep: str | None = None,
    ) -> tuple[list[CheckResult], bool]:
        acc_dir = self.project.harness / "acceptance"
        specs = list_spec_files(acc_dir)
        if not specs:
            return [], False

        runner_c = self.stack.container("runner")
        _run(["docker", "exec", runner_c, "sh", "-c", "rm -rf /runner/checks /runner/results && mkdir -p /runner/checks /runner/results"], check=True, timeout=30)

        for spec in specs:
            rel = spec.relative_to(acc_dir)
            if rel.parent != Path("."):
                _run(["docker", "exec", runner_c, "mkdir", "-p", f"/runner/checks/{rel.parent.as_posix()}"], check=True, timeout=30)
            _run(["docker", "cp", str(spec), f"{runner_c}:/runner/checks/{rel.as_posix()}"], check=True, timeout=30)

        p = _run(
            [
                "docker", "exec", "-w", "/runner", *self._env_args(),
                "-e", f"PW_WORKERS={self.workers}",
                runner_c, "npx", "playwright", "test", *(["--grep", grep] if grep else []),
            ],
            check=False,
            timeout=480,
        )
        (verify_dir / "playwright-stdout.log").write_text(REDACTOR.text(p.stdout + p.stderr))

        pw_dir = verify_dir / "playwright"
        if pw_dir.exists():
            shutil.rmtree(pw_dir)
        pw_dir.mkdir(parents=True)
        _run(["docker", "cp", f"{runner_c}:/runner/results/.", str(pw_dir)], check=False, timeout=60)

        report_path = pw_dir / "report.json"
        if not report_path.is_file():
            err_msg = REDACTOR.text((p.stderr or p.stdout).strip()[-300:]) or "Playwright produced no report.json"
            return [
                CheckResult(
                    id="PLAYWRIGHT",
                    status="error",
                    kind="unknown",
                    title="Playwright runner execution",
                    symptom=err_msg,
                    evidence_path=f"{evidence_virtual_prefix}/../playwright-stdout.log",
                )
            ], False

        raw_report = json.loads(report_path.read_text())
        checks = parse_playwright_report(raw_report, self.ledger, evidence_virtual_prefix=evidence_virtual_prefix)
        regression_ok = p.returncode == 0 and bool(checks) and all(c.status == "pass" for c in checks)
        return checks, regression_ok

    def _run_hidden_suite(self, run_id: str) -> tuple[list[CheckResult], bool]:
        """Hidden variants run in their own pass; raw results stay under .harness/hidden/runs/,
        which only the verifier can read. Returned results carry symptoms only."""
        hid_dir = self.project.harness / "hidden"
        specs = list_spec_files(hid_dir)
        if not specs:
            return [], True
        runner_c = self.stack.container("runner")
        _run(["docker", "exec", runner_c, "sh", "-c", "rm -rf /runner/checks /runner/results && mkdir -p /runner/checks /runner/results"], check=True, timeout=30)
        for spec in specs:
            _run(["docker", "cp", str(spec), f"{runner_c}:/runner/checks/{spec.name}"], check=True, timeout=30)
        p = _run(["docker", "exec", "-w", "/runner", *self._env_args(), "-e", f"PW_WORKERS={self.workers}", runner_c, "npx", "playwright", "test"],
                 check=False, timeout=480)
        out_dir = hid_dir / "runs" / run_id
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        (out_dir / "playwright-stdout.log").write_text(REDACTOR.text(p.stdout + p.stderr))
        _run(["docker", "cp", f"{runner_c}:/runner/results/.", str(out_dir)], check=False, timeout=60)
        report_path = out_dir / "report.json"
        if not report_path.is_file():
            return [CheckResult(id="HIDDEN", status="error", kind="unknown", title="hidden variant runner", hidden=True,
                                symptom="hidden variants could not run (see verifier-only logs)")], False
        cmap, _ = _ledger_map(self.ledger)
        raw = parse_playwright_report(json.loads(report_path.read_text()), self.ledger, evidence_virtual_prefix="/hidden")
        checks = [symptom_only(c, cmap) for c in raw]
        return checks, bool(checks) and all(c.status == "pass" for c in checks)

    # -- full pipeline
    def run(self, run_id: str) -> RunReport:
        """Execute every verification layer and persist full artifacts to `.harness/runs/<run>/verify/`."""
        t0 = time.perf_counter()
        verify_dir = self.project.harness / "runs" / run_id / "verify"
        verify_dir.mkdir(parents=True, exist_ok=True)
        ev_virtual = f"/runs/{run_id}/verify"

        # 0. Link checks named after ledger entries (author slip-up; changes the ledger, never the specs)
        autolink_checks(self.ledger, self.project.harness / "acceptance")
        from .tester import migrate_helpers   # harness helper fixes reach checks frozen before them (F68)
        migrate_helpers(self.project.harness)

        # Fast fix rounds: after a failed run and a code change, rerun only what failed, on the dev server.
        # Still failing → report in seconds. All fixed → fall through to the full clean verification.
        ws_now = git_workspace_hash(self.project.app)
        if self.quick_first and self._last_failed and ws_now != self._last_ws:
            quick = self._quick_recheck(run_id, t0, verify_dir, ev_virtual, ws_now)
            if quick is not None:
                return quick

        # 1. Hash verification
        hres = verify_hashes(self.project.harness)

        # 2. Static layer (the build step stands up the clean test environment)
        steps = (("typecheck", lambda: self._run_in_web("pnpm typecheck", verify_dir / "typecheck.log", f"{ev_virtual}/typecheck.log")),
                 ("lint", lambda: self._run_in_web("pnpm lint", verify_dir / "lint.log", f"{ev_virtual}/lint.log")),
                 ("migrations", lambda: self._run_migration_check(verify_dir / "migrations.log", f"{ev_virtual}/migrations.log")),
                 ("build", lambda: self._build_step(verify_dir, ev_virtual)))
        self._env = None
        self._runner_env = {}
        try:
            return self._run_rest(run_id, t0, verify_dir, ev_virtual, hres, steps)
        finally:
            if self._env is not None:
                self._env.down()
            self._runner_env = {}

    def _build_step(self, verify_dir: Path, ev_virtual: str) -> LayerResult:
        if not self.test_env:
            return self._run_next_build_oneoff(verify_dir / "next-build.log", f"{ev_virtual}/next-build.log")
        from .testenv import TestEnv
        self._env = TestEnv(self.stack)
        res = self._env.up(verify_dir / "test-env.log", f"{ev_virtual}/test-env.log")
        log = verify_dir / "test-env.log"
        if not res.ok and log.is_file() and re.search(r": not found|exit code 127|ERR_PNPM", log.read_text()):
            # The environment itself flaked (a tool missing from the shared node_modules mid-run), not the app:
            # one clean retry before blaming the build (F75).
            self._env.down()
            self._env = TestEnv(self.stack)
            res = self._env.up(log, f"{ev_virtual}/test-env.log")
        if res.ok:
            self._runner_env = self._env.runner_env()
        return LayerResult(ok=res.ok, summary=res.summary, log_path=res.log_path)

    def _uncovered(self) -> list:
        """Approved requirements with no linked check present in the specs, minus ones already judged
        untestable for their current wording."""
        spec_ids = set(extract_all_spec_check_ids(self.project.harness / "acceptance"))
        skip = _load_untestable(self.project.harness)
        core = set(core_ids(self.ledger))     # details are built, not proven (F95)
        return [e for e in self.ledger.by_status("approved", "done")
                if e.id in core and not any(c in spec_ids for c in e.checks) and skip.get(e.id) != _statement_key(e)]

    def _run_tester(self, run_id: str) -> bool:
        """Returns True when the tester ran (and may have frozen checks)."""
        reqs = self._uncovered()
        if not (self.tester and self._env is not None and self._runner_env and reqs):
            return False
        self.progress("tester", "run", f"{len(reqs)} requirement(s)")
        try:
            outcome = self.tester(self._env, reqs, run_id)
        except Exception as e:  # a tester crash must not hide the rest of the verdict
            self.progress("tester", "fail", f"{type(e).__name__}: {str(e)[:60]}")
            return False
        for f in outcome.frozen:
            self.progress("check", "ok" if f["outcome"] == "pass" else "fail", f"{f['requirement_id']} {f['expectation'][:70]}")
        if outcome.untestable:
            skip = _load_untestable(self.project.harness)
            for eid, reason in outcome.untestable.items():
                e = self.ledger.entries.get(eid)
                if e is None:
                    continue
                skip[eid] = _statement_key(e)
                self.ledger.flag_conflict(eid, f"The tester can't check this from the running app: {reason}", by="tester")
            write_json(self.project.harness / "acceptance" / "untestable.json", skip)
        write_json(self.project.harness / "runs" / run_id / "tester.json", {
            "frozen": outcome.frozen, "untestable": outcome.untestable, "flaky": outcome.flaky,
            "unreported": outcome.unreported, "rejected": getattr(outcome, "rejected", {}),
            "probes": [p.__dict__ for p in outcome.probes]})
        self.progress("tester", "ok", outcome.summary())
        return True

    def _run_rest(self, run_id: str, t0: float, verify_dir: Path, ev_virtual: str, hres, steps) -> RunReport:
        static: dict[str, LayerResult] = {}
        for name, fn in steps:
            self.progress(name, "run")
            static[name] = fn()
            self.progress(name, "ok" if static[name].ok else "fail", "" if static[name].ok else static[name].summary[:80])
        static_ok = all(lr.ok for lr in static.values())

        # 3. Boot/runtime layer (HTTP boot gate + Playwright browser runtime + F10 URL check + Potemkin probes)
        self.progress("boot", "run")
        boot: BootResult = boot_gate(self.stack)
        self.progress("boot", "ok" if boot.ok else "fail", f"{len(boot.routes)} pages")
        static_routes, _ = discover_routes(self.project.app)
        page_routes = [r for r in static_routes if not r.startswith("/api/") and r != "/api"]
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_requests: list[str] = []
        url_secret_leaks: list[str] = []
        potemkin_findings: list[str] = []

        if boot.healthy and page_routes:
            self.progress("runtime", "run")
            probe = self._run_runtime_probe(page_routes, verify_dir)
            console_errors = [REDACTOR.text(x) for x in probe.get("console_errors") or []]
            page_errors = [REDACTOR.text(x) for x in probe.get("page_errors") or []]
            failed_requests = [REDACTOR.text(x) for x in probe.get("failed_requests") or []]
            url_secret_leaks = [REDACTOR.text(x) for x in probe.get("url_secret_leaks") or []]
            potemkin_findings = [REDACTOR.text(x) for x in probe.get("potemkin_findings") or []]

        open_api: list[str] = []
        if boot.healthy:
            self.progress("open-api", "run")
            open_api, open_api_notes = self._run_open_api_sweep()
            potemkin_findings += open_api
            for n in open_api_notes:
                self.progress("open-api", "ok", n[:90])
            self.progress("open-api", "ok" if not open_api else "fail", "" if not open_api else f"{len(open_api)} open route(s)")

        boot_ok = (
            boot.ok
            and not console_errors
            and not page_errors
            and not failed_requests
            and not url_secret_leaks
        )
        potemkin_ok = not potemkin_findings
        if boot.healthy and page_routes:
            n_runtime = len(console_errors) + len(page_errors) + len(failed_requests) + len(url_secret_leaks)
            self.progress("runtime", "ok" if n_runtime == 0 else "fail", "" if n_runtime == 0 else f"{n_runtime} problem(s)")

        # 4a. Spec-only tester writes checks for requirements that have none (clean env only). It freezes
        # new checks into the manifest, so verify hashes again afterwards (the first run has no manifest
        # until the tester writes one).
        # Fail fast: while a quick layer fails, the builder hears about it now instead of after a tester round
        # (minutes). The tester runs once the quick layers are clean.
        quick_fail = (not static_ok) or (not boot_ok) or bool(open_api)
        if quick_fail and self._uncovered():
            self.progress("tester", "skip", "after the quick checks pass")
        elif self._run_tester(run_id):
            hres = verify_hashes(self.project.harness)

        # 4. End-to-end + Data round-trip + Negative + Full Regression Playwright suite
        checks: list[CheckResult] = []
        regression_ok = False
        hidden_checks: list[CheckResult] = []
        hidden_ok = True
        if boot.healthy:
            self.progress("e2e", "run")
            checks, regression_ok = self._run_playwright_suite(verify_dir, f"{ev_virtual}/playwright")
            n_pass = sum(1 for c in checks if c.status == "pass")
            self.progress("e2e", "ok" if regression_ok else "fail", f"{n_pass}/{len(checks)} passed")
            if self.hidden:
                self.progress("hidden", "run")
                hidden_checks, hidden_ok = self._run_hidden_suite(run_id)
                if hidden_checks:
                    self.progress("hidden", "ok" if hidden_ok else "fail", f"{sum(1 for c in hidden_checks if c.status == 'pass')}/{len(hidden_checks)}")

        # Capture server logs for post-mortem diagnosis (TeleGen §6.2)
        (verify_dir / "web.log").write_text(REDACTOR.text(self.stack.logs("web", 300)))

        # 5. Stub & template-leftover scan (§6.5)
        stubs = scan_stubs(self.project.app, self.ledger)
        stub_findings = [s.format() for s in stubs]
        stub_scan_ok = not stub_findings
        self.progress("stubs", "ok" if stub_scan_ok else "fail", "" if stub_scan_ok else f"{len(stub_findings)} finding(s)")

        # 6. Ledger coverage check (every approved/done non-deferred entry has ≥1 linked passing check)
        missing_cov = set(check_ledger_coverage(self.ledger, self.project.harness / "acceptance", include_done=True))
        passed_ids = {c.id for c in checks if c.status == "pass"}
        for entry in self.ledger.by_status("approved", "done"):
            if not any(cid in passed_ids for cid in entry.checks):
                missing_cov.add(entry.id)
        core = set(core_ids(self.ledger))
        missing_cov = {eid for eid in missing_cov if eid in core}      # only core requirements need a proof (F95)
        accepted = load_accepted(self.project.harness)
        missing_cov = {eid for eid in missing_cov
                       if not (eid in accepted and eid in self.ledger.entries
                               and accepted[eid] == _statement_key(self.ledger.entries[eid]))}

        git_sha = self.project.head()
        ws_hash = git_workspace_hash(self.project.app)

        report = RunReport(
            run_id=run_id,
            git_sha=git_sha,
            workspace_hash=ws_hash,
            hashes_ok=hres.ok,
            hash_detail=hres.summary(),
            static_ok=static_ok,
            static=static,
            boot_ok=boot_ok,
            boot_summary=boot.summary().splitlines()[0],
            routes=boot.routes,
            console_errors=console_errors,
            page_errors=page_errors,
            failed_requests=failed_requests,
            url_secret_leaks=url_secret_leaks,
            checks=checks,
            hidden_checks=hidden_checks,
            hidden_ok=hidden_ok,
            regression_ok=regression_ok,
            missing_ledger_checks=sorted(missing_cov),
            stub_scan_ok=stub_scan_ok,
            stub_findings=stub_findings,
            potemkin_ok=potemkin_ok,
            potemkin_findings=potemkin_findings,
            duration_s=round(time.perf_counter() - t0, 2),
            evidence_dir=ev_virtual,
        )
        write_json(verify_dir / "run_report.json", report.model_dump())
        write_json(self.project.harness / "runs" / "latest_run_report.json", report.model_dump())
        self._last_failed = [c.id for c in checks if c.status != "pass"]
        self._last_ws, self._last_checks = ws_hash, list(checks)
        return report

    def run_checks_dev(self, check_ids: list[str], out_dir: Path) -> list[CheckResult]:
        """Run the named frozen checks once against the dev server (seconds, not a clean rebuild). Used after
        each slice is built and after a slice fix (F95)."""
        if not check_ids:
            return []
        out_dir.mkdir(parents=True, exist_ok=True)
        saved, self._runner_env = self._runner_env, {}
        try:
            ids = "|".join(re.escape(c) for c in check_ids)
            checks, _ = self._run_playwright_suite(out_dir, str(out_dir), grep=rf"\[({ids})\]")
        finally:
            self._runner_env = saved
        return checks

    def _quick_recheck(self, run_id: str, t0: float, verify_dir: Path, ev_virtual: str, ws: str) -> RunReport | None:
        self.progress("quick", "run", f"rechecking the {len(self._last_failed)} that failed")
        tc = self._run_in_web("pnpm typecheck", verify_dir / "typecheck.log", f"{ev_virtual}/typecheck.log")
        checks: list[CheckResult] = []
        if tc.ok:
            ids = "|".join(re.escape(c) for c in self._last_failed)
            checks, _ = self._run_playwright_suite(verify_dir, f"{ev_virtual}/playwright", grep=rf"\[({ids})\]")
        still = [c.id for c in checks if c.status != "pass"]
        if tc.ok and checks and not still:
            self.progress("quick", "ok", "all fixed; running the full clean verification")
            return None
        self.progress("quick", "fail", f"{len(still) or len(self._last_failed)} still failing" if tc.ok else "typecheck fails")
        self._last_failed, self._last_ws = (still or self._last_failed), ws
        hres = verify_hashes(self.project.harness)
        rerun = {c.id for c in checks}
        carried = [c for c in self._last_checks if c.id not in rerun and c.status == "pass"]   # passed last full run
        report = RunReport(run_id=run_id, git_sha=self.project.head(), workspace_hash=ws, hashes_ok=hres.ok,
                           hash_detail=hres.summary(), static_ok=tc.ok, static={"typecheck": tc}, boot_ok=True,
                           boot_summary="not rechecked (quick)", checks=carried + checks, regression_ok=False, quick=True,
                           duration_s=round(time.perf_counter() - t0, 2), evidence_dir=ev_virtual)
        write_json(verify_dir / "run_report.json", report.model_dump())
        write_json(self.project.harness / "runs" / "latest_run_report.json", report.model_dump())
        return report
