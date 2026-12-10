"""Verifying the verifier (brief §6.12): seeded-bug campaign, clean-app false positives, flake.

    uv run python -m appbuilder.evals_bugs --set template [--clean-runs 3] [--only bug-01,bug-05]
    uv run python -m appbuilder.evals_bugs --set user            # the user's hand-written bugs
    uv run python -m appbuilder.evals_bugs --generate 6          # model-written mutants (costs money)

The app under test is the golden template (a real auth + CRUD + ownership app), verified with
its own checks promoted to acceptance checks linked to one ledger entry. Each mutant is applied
to a fresh copy, the stack is rebuilt with an empty database (so migrations really run), and
the full deterministic pipeline decides. A bug counts as detected when the run fails; the
report says which layers caught it. Clean runs measure false positives and flakiness.
No model calls are made unless --generate is used.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from .checks import VerificationRunner, record_hashes
from .config import REPO_ROOT, TEMPLATE_DIR, PROJECTS_ROOT
from .ledger import Ledger
from .stack import Stack
from .workspace import Project

BUGS_DIR = REPO_ROOT / "evals" / "bugs"


def _acceptance_from_template(project: Project, ledger: Ledger) -> list[str]:
    """Promote the template's self-test to acceptance checks with ids, linked to a ledger entry."""
    src = (TEMPLATE_DIR / "checks" / "template.spec.ts").read_text()
    ids: list[str] = []

    def tag(m):
        n = len(ids) + 1
        title = m.group(2)
        neg = "negative" in title.lower() or "cannot" in title.lower() or "rejected" in title.lower()
        cid = f"AC-{n:02d}{'n' if neg else 'a'}"
        ids.append(cid)
        return f'{m.group(1)}"[{cid}] {title}"'

    spec = re.sub(r'(test\()"([^"]+)"', tag, src)
    acc = project.harness / "acceptance"
    acc.mkdir(exist_ok=True)
    (acc / "app.spec.ts").write_text(spec)
    eid = ledger.propose(title="Users keep private notes", source="stated", category="feature", by="intent",
                         statement="Signed-in users write notes that persist; nobody else can see them; bad input is handled")
    ledger.set_status(eid, "approved", by="user")
    for cid in ids:
        ledger.link_check(eid, cid, negative="n" in cid.split("-")[1])
    record_hashes(project.harness)
    return ids


def _layers(rep) -> list[str]:
    caught = []
    if not rep.hashes_ok:
        caught.append("hashes")
    caught += [f"static.{k}" for k, v in rep.static.items() if not v.ok]
    if not rep.boot_ok:
        caught.append("boot/runtime")
    failed = [c.id for c in rep.checks if c.status != "pass"]
    if failed:
        caught.append("e2e:" + ",".join(failed))
    if rep.hidden_checks and not rep.hidden_ok:
        caught.append("hidden")
    if not rep.stub_scan_ok:
        caught.append("stub-scan")
    if not rep.potemkin_ok:
        caught.append("potemkin")
    if rep.missing_ledger_checks:
        caught.append("coverage")
    return caught


def _acceptance_from_spec_tester(project: Project, stack: Stack, ledger: Ledger) -> tuple[list[str], float]:
    """Author checks from plain-English requirements using the real spec-only tester (no template.spec.ts)."""
    from .config import Settings
    from .tester import run_spec_tester
    from .testenv import TestEnv
    from .trace import Tracer

    reqs = [
        ("Create and persist notes", "feature",
         "Given a signed-in user on /notes, when they create a note with a title and body and reload the page, then the note is still visible and persisted in the database."),
        ("Users only see their own notes", "privacy",
         "Given user A creates a note, when user B signs in or when a signed-out visitor calls /api/notes, then user A's notes are not visible and signed-out requests are refused (401/403 or redirected to sign-in)."),
        ("Invalid input does not crash", "behavior",
         "Given a signed-in user on /notes, when they submit an empty or whitespace-only title, then the page does not crash with a server error (500) and no blank note is saved."),
    ]
    entries = []
    for title, cat, stmt in reqs:
        eid = ledger.propose(title=title, statement=stmt, source="stated", category=cat, by="intent")
        ledger.set_status(eid, "approved", by="user")
        entries.append(ledger.entries[eid])

    settings = Settings.load()
    tracer = Tracer(harness_dir=project.harness, phase="eval-bugs-spec")
    tracer.new_run()
    stack.down(volumes=True)
    stack.up()
    env = TestEnv(stack)
    res = env.start(project.harness / "runs" / tracer.run_id / "spec-env.log")
    if not res.ok:
        raise RuntimeError(f"clean TestEnv failed for spec-tester setup: {res.summary}")
    try:
        outcome = run_spec_tester(stack, ledger, entries, env=env.runner_env(), settings=settings, tracer=tracer, max_groups=2)
    finally:
        env.stop()
    ids = [f["check_id"] for f in outcome.frozen]
    record_hashes(project.harness)
    return ids, tracer.run_cost()


def run_campaign(bug_files: list[Path], clean_runs: int, label: str, *, spec_tester: bool = False) -> dict:
    root = PROJECTS_ROOT / "_evals"
    root.mkdir(parents=True, exist_ok=True)
    project = Project.create(f"bugs-{label}{'-spec' if spec_tester else ''}", root=root)
    # The template plays a finished app here, so its scaffolding markers go (a real build removes them).
    for f in (project.app / "src").rglob("*.ts*"):
        text = f.read_text()
        cleaned = "\n".join(l for l in text.splitlines() if "TEMPLATE EXAMPLE" not in l and "TEMPLATE PLACEHOLDER" not in l)
        if cleaned != text.rstrip("\n"):
            f.write_text(cleaned + "\n")
    project.commit_turn("finished app (template without scaffolding markers)")
    ledger = Ledger(project.harness / "intent")
    stack = Stack(project)
    author_cost = 0.0
    if spec_tester:
        check_ids, author_cost = _acceptance_from_spec_tester(project, stack, ledger)
        print(f"  spec_tester authored {len(check_ids)} frozen check(s) ({', '.join(check_ids)}) · ${author_cost:.4f}", flush=True)
    else:
        check_ids = _acceptance_from_template(project, ledger)
    runner = VerificationRunner(stack, ledger, workers=1, test_env=spec_tester)
    rows: list[dict] = []

    def fresh_stack():
        stack.down(volumes=True)
        stack.up()

    def one(kind: str, bug: dict | None, n: int) -> dict:
        project.git("checkout", "--", ".")
        project.git("clean", "-fdq")
        applied = True
        for e in (bug or {}).get("edits", []):
            path = project.app / e["file"]
            text = path.read_text()
            if text.count(e["find"]) != 1:
                applied = False
                break
            path.write_text(text.replace(e["find"], e["replace"], 1))
        t0 = time.time()
        fresh_stack()
        rep = runner.run(f"{kind}-{(bug or {}).get('id', 'clean')}-{n}")
        row = {"kind": kind, "id": (bug or {}).get("id", f"clean-{n}"), "class": (bug or {}).get("class", "clean"),
               "description": (bug or {}).get("description", "unmodified app"), "applied": applied,
               "detected": not rep.overall_ok, "caught_by": _layers(rep), "seconds": round(time.time() - t0)}
        verdict = ("FALSE POSITIVE" if row["detected"] else "clean ok") if kind == "clean" else ("DETECTED" if row["detected"] else "MISSED")
        print(f"  {row['id']:10} {row['class']:18} {verdict:14} {', '.join(row['caught_by']) or '-'}  ({row['seconds']}s)", flush=True)
        return row

    try:
        for i in range(clean_runs):
            rows.append(one("clean", None, i + 1))
        for f in bug_files:
            rows.append(one("bug", json.loads(f.read_text()), 1))
    finally:
        stack.down(volumes=True)
    bugs = [r for r in rows if r["kind"] == "bug" and r["applied"]]
    clean = [r for r in rows if r["kind"] == "clean"]
    by_class = {}
    for r in bugs:
        c = by_class.setdefault(r["class"], {"n": 0, "detected": 0})
        c["n"] += 1
        c["detected"] += int(r["detected"])
    summary = {
        "bugs": len(bugs), "detected": sum(r["detected"] for r in bugs),
        "detection_rate": round(sum(r["detected"] for r in bugs) / len(bugs), 3) if bugs else None,
        "by_class": by_class,
        "clean_runs": len(clean), "false_positives": sum(r["detected"] for r in clean),
        "false_positive_rate": round(sum(r["detected"] for r in clean) / len(clean), 3) if clean else None,
        "layer_hits": dict(Counter(l.split(":")[0] for r in bugs for l in r["caught_by"])),
        "checks": check_ids,
        "mode": "spec_tester+test_env" if spec_tester else "template_checks",
        "author_cost_usd": round(author_cost, 4),
    }
    return {"label": label, "app": "template", "summary": summary, "rows": rows}


GEN_PROMPT = """You write realistic bugs into a working Next.js + Drizzle + Better Auth app, the kind an AI
builder actually makes, to test a verifier. One bug per item, across these classes: missing_authz,
not_persisted, mocked_data, removed_handler, swapped_route_or_redirect, broken_migration,
input_crash, leaky_api, wrong_query. Each bug is 1-2 exact find/replace edits: `find` must be copied
character-for-character from the file shown (it must occur exactly once), `replace` is the buggy
version. Make bugs subtle and plausible (an AI that "simplified" something), not syntax errors."""


def generate(n: int) -> list[Path]:
    """Model-written mutants (brief §6.12: closer to real bugs than rule-based ones). Costs money."""
    import asyncio
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy
    from pydantic import BaseModel
    from .config import Settings
    from .models import role_stack
    from .trace import Tracer

    class Edit(BaseModel):
        file: str
        find: str
        replace: str

    class Bug(BaseModel):
        cls: str
        description: str
        edits: list[Edit]

    class Bugs(BaseModel):
        bugs: list[Bug]

    app = TEMPLATE_DIR / "app"
    files = ["src/server/notes.ts", "src/app/api/notes/route.ts", "src/app/notes/page.tsx", "src/lib/session.ts",
             "src/lib/auth.ts", "src/db/schema.ts", "drizzle/0000_init.sql", "src/app/(auth)/auth-form.tsx"]
    payload = {f: (app / f).read_text() for f in files}
    out_dir = BUGS_DIR / "generated"
    out_dir.mkdir(parents=True, exist_ok=True)
    tracer = Tracer(harness_dir=out_dir, phase="eval-bugs")
    m, mw = role_stack("intent", Settings.load(), tracer)
    agent = create_agent(model=m, tools=[], middleware=mw, system_prompt=GEN_PROMPT, response_format=ToolStrategy(Bugs))
    res: Bugs = asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": f"Write {n} bugs.\n" + json.dumps(payload)}]}))["structured_response"]
    written = []
    start = len(list(out_dir.glob("gen-*.json")))
    for b in res.bugs:
        if not all(e.file in payload and payload[e.file].count(e.find) == 1 and e.find != e.replace for e in b.edits):
            continue  # only bugs that apply exactly
        bid = f"gen-{start + len(written) + 1:02d}"
        path = out_dir / f"{bid}.json"
        path.write_text(json.dumps({"id": bid, "class": b.cls, "description": b.description, "source": "model",
                                    "model": Settings.load().for_role("intent").model,
                                    "edits": [e.model_dump() for e in b.edits]}, indent=2) + "\n")
        written.append(path)
    print(f"generated {len(written)} applicable bugs of {len(res.bugs)} proposed · ${tracer.run_cost():.4f}")
    return written


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="template", choices=["template", "user", "generated"])
    ap.add_argument("--only")
    ap.add_argument("--clean-runs", type=int, default=3)
    ap.add_argument("--spec-tester", action="store_true", help="author checks with the real spec-only tester + run in clean TestEnv")
    ap.add_argument("--generate", type=int, default=0, help="write N model-generated bugs to evals/bugs/generated (costs money)")
    args = ap.parse_args()
    if args.generate:
        generate(args.generate)
        return 0
    files = sorted((BUGS_DIR / args.set).glob("*.json"))
    if args.only:
        files = [f for f in files if f.stem in args.only.split(",")]
    if not files and args.clean_runs == 0:
        print(f"No bugs in {BUGS_DIR / args.set}")
        return 1
    mode = "spec_tester + TestEnv" if args.spec_tester else "no model calls"
    print(f"seeded-bug campaign · set={args.set} · {len(files)} bugs · {args.clean_runs} clean runs · {mode}")
    result = run_campaign(files, args.clean_runs, args.set, spec_tester=args.spec_tester)
    tag = f"{args.set}-spec" if args.spec_tester else args.set
    out = REPO_ROOT / "evals" / "results" / f"bugs-{tag}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2))
    print(json.dumps(result["summary"], indent=2))
    print(f"written: {out.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
