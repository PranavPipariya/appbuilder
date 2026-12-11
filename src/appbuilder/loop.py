"""Build as you go (F95): slices of the plan, each checked as it lands, then a light final pass.

The old loop built everything, then verified everything in a clean production build with a frozen browser check
per requirement, run twice. Three sentences became 22 requirements, verification took longer than building, and
most failures were the verifier's own mistakes, each buying another builder round.

Now:

1. The core requirements (what the user asked for, plus privacy; `ledger.core_ids`) are grouped into 2-5
   slices in build order. Details (defaults, empty states, layout, design) are built but not proven.
2. For each slice, in ONE builder memory: build the slice → the tester writes and runs a quick check per
   requirement against the dev server (one run; a failure is confirmed by a second) → if a check fails, the
   builder fixes it right away (at most two tries) → next slice.
3. Final pass: the clean production build, boot, signed-out API sweep and every slice check once. One fix
   try if something real fails. Then the user gets the result. Nothing blocks: unproven or failing items are
   listed, and deploy stays available.

Everything that touches a model or Docker is injected (`Deps`), so the loop itself is tested with stand-ins in
seconds (tests/test_loop.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol


@dataclass
class Slice:
    name: str
    ids: list[str]                      # core requirement ids built and checked in this slice


@dataclass
class CheckRun:
    passed: list[str] = field(default_factory=list)                     # check ids
    failed: list[tuple[str, str, str]] = field(default_factory=list)    # (check id, requirement id, symptom)
    unchecked: list[str] = field(default_factory=list)                  # requirement ids the tester couldn't check

    @property
    def ok(self) -> bool:
        return not self.failed


@dataclass
class Final:
    ok: bool
    layers_ok: bool                                  # production build, boot, API sweep, check integrity
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    unproven: list[str] = field(default_factory=list)
    report: str = ""


@dataclass
class Outcome:
    ok: bool
    slices: list[tuple[str, str]] = field(default_factory=list)     # (slice name, "ok" | "failing" | "unchecked")
    final: Final | None = None
    stopped: str = ""                                                # why the loop stopped early, if it did


class Deps(Protocol):
    async def build(self, brief: str, thread: str) -> None: ...
    def refused(self) -> bool: ...
    async def check_slice(self, ids: list[str]) -> CheckRun: ...
    async def rerun(self, check_ids: list[str]) -> CheckRun: ...
    async def final(self) -> Final: ...
    async def recheck(self, failed: list[tuple[str, str, str]]) -> list[str]: ...
    def say(self, msg: str) -> None: ...
    def titles(self, ids: list[str]) -> str: ...


SLICE_FIX_TRIES = 2


def _sig(symptom: str) -> str:
    return re.sub(r"[0-9a-f]{6,}|\d+", "#", (symptom or "")[:120])


def shared_symptom(failed: list[tuple[str, str, str]]) -> bool:
    """Two or more checks failing the same way: almost always one cause in the checks, not several app bugs."""
    sigs = [_sig(f[2]) for f in failed if f[2]]
    return any(sigs.count(s) >= 2 for s in set(sigs))


def slice_brief(i: int, n: int, sl: Slice, titles: str, first: bool) -> str:
    head = (f"Slice {i + 1} of {n}: {sl.name}. Build these requirements so they work end to end in the running "
            f"app: {titles}.")
    if first:
        head = ("Build the app in slices; each slice is checked like a user would before the next one starts. "
                "First, set up what the whole plan needs (database tables for every slice, layout, navigation, the "
                "chosen design direction), then " + head[0].lower() + head[1:])
    else:
        head += (" Inspect the existing files in /app (schema, layout, routes) before editing so you build "
                 "cleanly on what earlier slices already created. If an earlier slice already implemented "
                 "this cleanly and nothing needs changing, confirm briefly and stop without rebuilding.")
    return (head + " Follow the other approved requirements (details like empty states, validation and layout) "
            "as you go; they aren't checked separately. Do NOT run `pnpm build` during a slice (the final check "
            "runs the clean production build); just keep typecheck clean and confirm the dev server works. "
            "Don't write tests. When this slice works, stop with one line saying what you built.")


def fix_brief(failed: list[tuple[str, str, str]], scope: str) -> str:
    lines = "\n".join(f"- {cid} ({rid}): {sym[:400]}" for cid, rid, sym in failed[:8])
    return (f"These checks of {scope} fail. Fix the APP so they pass (the checks act like a user and are right "
            f"unless they ask for something the requirement doesn't). Don't write tests, don't rename visible text "
            f"or labels that other checks use. Then stop with one line.\n{lines}")


async def run_loop(deps: Deps, slices: list[Slice], *, thread: str, edit_brief: str | None = None,
                   check_only: bool = False) -> Outcome:
    """Build the slices (or the one edit), checking as it goes; then the light final pass."""
    out = Outcome(ok=False)
    if edit_brief is not None:
        await deps.build(edit_brief, thread)
        if deps.refused():
            out.stopped = "provider"
            return out
    for i, sl in enumerate(slices):
        slice_thread = f"{thread}-s{i + 1}"
        deps.say(f"◆ {'Testing' if check_only else 'Step'} {i + 1} of {len(slices)} · {sl.name}")
        if not check_only:     # "keep going" on a built app: test what isn't tested yet, fix only what fails (F104)
            await deps.build(slice_brief(i, len(slices), sl, deps.titles(sl.ids), first=i == 0), slice_thread)
            if deps.refused():
                out.stopped = "provider"
                return out
        run = await deps.check_slice(sl.ids)
        if deps.refused():
            out.stopped = "provider"
            return out
        tries = 0
        while run.failed and tries < SLICE_FIX_TRIES:
            if shared_symptom(run.failed):
                retired = await deps.recheck(run.failed)
                run.failed = [f for f in run.failed if f[0] not in retired]
                if not run.failed:
                    break
            tries += 1
            await deps.build(fix_brief(run.failed, f"slice {i + 1} ({sl.name})"), slice_thread)
            if deps.refused():
                out.stopped = "provider"
                return out
            again = await deps.rerun([f[0] for f in run.failed])
            run = CheckRun(passed=run.passed + again.passed, failed=again.failed, unchecked=run.unchecked)
        state = "failing" if run.failed else ("unchecked" if run.unchecked and not run.passed else "ok")
        out.slices.append((sl.name, state))
        deps.say({"ok": f"  ✓ {sl.name} works · tried it like a user",
                  "failing": f"  ✗ {sl.name} · {len(run.failed)} thing(s) still not working; moving on, they're in the final list",
                  "unchecked": f"  ○ {sl.name} · built, but couldn't be tried automatically"}[state])
    fin = await deps.final()
    if deps.refused():
        out.stopped = "provider"
        out.final = fin
        return out
    if not fin.ok and (fin.failed or not fin.layers_ok):
        real = fin.failed
        if fin.failed and shared_symptom(fin.failed):
            retired = await deps.recheck(fin.failed)
            real = [f for f in fin.failed if f[0] not in retired]
        if real or not fin.layers_ok:
            parts = []
            if not fin.layers_ok:
                parts.append(
                    "The finished app fails its production checks (build, boot or the signed-out API sweep). "
                    "Fix the cause and confirm with `pnpm build`, then stop with one line.\n" + fin.report[:4000]
                )
            if real:
                parts.append(fix_brief(real, "the finished app"))
            await deps.build("\n\n".join(parts), f"{thread}-final")
            if deps.refused():
                out.stopped = "provider"
                out.final = fin
                return out
        fin = await deps.final()
    out.final = fin
    out.ok = fin.ok
    return out


async def make_slices(core: list[tuple[str, str, str]], ask_model: Callable[[str], Awaitable[list[dict]]] | None) -> list[Slice]:
    """Group core requirements (id, title, statement) into 1-3 cohesive slices (up to 4 for larger apps) in
    build order. A cheap model call when available; otherwise a plain grouping (sign-up first, privacy last,
    the rest in chunks of 4)."""
    if not core:
        return []
    if len(core) <= 2:
        return [Slice(" & ".join(t for _, t, _ in core)[:60], [i for i, _, _ in core])]
    if ask_model is not None:
        try:
            raw = await ask_model(
                "Group these requirements of a web app into 1 to 3 cohesive slices (up to 4 only for larger "
                "multi-page apps) in the order a builder should build them. Put tightly coupled actions on the "
                "same screen in the SAME slice — never split add, toggle, sort, clear, and reload-persistence "
                "of one list into separate slices. Privacy or sharing goes in the last slice. Every id exactly once.\n"
                + "\n".join(f"{i}: {t} — {s}" for i, t, s in core))
            ids = {i for i, _, _ in core}
            out, seen = [], set()
            for g in raw:
                got = [x for x in g.get("ids", []) if x in ids and x not in seen]
                if got:
                    out.append(Slice(str(g.get("name") or got[0])[:60], got))
                    seen.update(got)
            missing = [i for i, _, _ in core if i not in seen]
            if missing:
                out.append(Slice("The rest", missing))
            if out:
                return out
        except Exception:
            pass
    first = [c for c in core if re.search(r"(?i)sign|account|auth|log ?in", c[1])]
    last = [c for c in core if re.search(r"(?i)privacy|private|share|sharing|invite", c[1]) and c not in first]
    mid = [c for c in core if c not in first and c not in last]
    groups = ([first] if first else []) + [mid[k:k + 4] for k in range(0, len(mid), 4)] + ([last] if last else [])
    return [Slice(" & ".join(t for _, t, _ in g)[:60], [i for i, _, _ in g]) for g in groups if g]
