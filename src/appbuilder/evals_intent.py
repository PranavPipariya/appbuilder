"""Intent evaluation (brief §9): simulated user + question metrics over an eval set.

    uv run python -m appbuilder.evals_intent --set optimisation [--limit N] [--only opt-01,opt-02]

The simulated user answers ONLY what the plan card asks, ONLY from the case's hidden facts,
says "you decide" when no fact covers it, and never volunteers anything (user's edit 2).
A matcher maps asked questions to the hand-labelled decisions. Results are written to
evals/results/ with the models that produced them.

The holdout set is never read by this module unless --set holdout is passed explicitly
(reserved for the final run, Phase 11).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from pydantic import BaseModel, Field

from .config import REPO_ROOT, Profile, Settings
from .intent import Answer, Candidate, IntentResult, PlanCard, Review, draft_intent, run_plan
from .models import role_stack
from .trace import Tracer

HOLDOUT_DIR = Path.home() / "appbuilder-evals" / "holdout"


def verify_holdout() -> str:
    """The holdout is read once, at the final run, and only if it's the set that was hashed up front."""
    import hashlib
    recorded = (REPO_ROOT / "evals" / "HOLDOUT.sha256")
    if not recorded.exists():
        raise SystemExit("No evals/HOLDOUT.sha256 recorded: the holdout set isn't finalized yet.")
    manifest = HOLDOUT_DIR / "MANIFEST.sha256"
    lines = manifest.read_text().splitlines()
    for line in lines:
        digest, name = line.split(maxsplit=1)
        if hashlib.sha256((HOLDOUT_DIR.parent / name.strip()).read_bytes()).hexdigest() != digest:
            raise SystemExit(f"Holdout file changed since it was hashed: {name}")
    combined = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if combined != recorded.read_text().split()[0]:
        raise SystemExit("Holdout manifest doesn't match the recorded hash.")
    return combined


# ------------------------------------------------------------------ simulated user

class SimAnswer(BaseModel):
    mode: Literal["option", "free", "you_decide"]
    option: int | None = None
    text: str | None = None
    fact_used: str | None = Field(default=None, description="The fact topic the answer came from, if any")


class SimReview(BaseModel):
    extras: list[int] = Field(default_factory=list, description="Indexes of extras the facts explicitly require")
    drop_core: list[int] = Field(default_factory=list, description="Indexes of reference core features the facts say are NOT wanted")
    add_stretch: list[int] = Field(default_factory=list, description="Indexes of reference stretch features the facts explicitly require")


SIM_PROMPT = """You simulate a user answering an app builder's clarifying question. You know ONLY the
facts below. Rules: answer only from the facts; if a fact settles the question, pick the option
that matches it (or give free text if no option matches); if no fact covers it, or the topic is
listed under you_decide, answer you_decide. Never add information that wasn't asked for."""

SIM_REVIEW_PROMPT = """You simulate a user reviewing a plan. You know ONLY the facts below. Pick extras
or stretch features only if a fact explicitly requires them; drop core features only if a fact
explicitly says they're not wanted. Otherwise change nothing."""


class SimUser:
    def __init__(self, case: dict, settings: Settings, tracer: Tracer) -> None:
        self.case, self.settings, self.tracer = case, settings, tracer
        self.log: list[dict] = []
        intent = case["hidden_intent"]
        self.facts = json.dumps({"facts": intent.get("facts", {}), "you_decide": intent.get("you_decide", [])}, indent=1)

    def _agent(self, schema, prompt):
        model, mw = role_stack("intent", self.settings, self.tracer)
        return create_agent(model=model, tools=[], middleware=mw, system_prompt=f"{prompt}\n\n{self.facts}", response_format=ToolStrategy(schema))

    async def answer(self, candidate: Candidate, round_no: int) -> Answer:
        q = {"question": candidate.question, "options": [o.label for o in candidate.options]}
        out: SimAnswer = (await self._agent(SimAnswer, SIM_PROMPT).ainvoke({"messages": [{"role": "user", "content": json.dumps(q)}]}))["structured_response"]
        self.log.append({"q": candidate.id, "topic": candidate.topic, **out.model_dump()})
        if out.mode == "option" and out.option is not None and 0 <= out.option < len(candidate.options):
            return Answer(candidate, option=out.option)
        if out.mode == "free" and out.text:
            return Answer(candidate, free_text=out.text)
        return Answer(candidate, you_decide=True)

    async def review(self, card: PlanCard) -> Review:
        d = card.draft
        extras = card.extras()
        if not extras and not d.reference:
            return Review(approved=True)
        view = {"extras": [x.title for x in extras],
                "reference_core": d.reference.core if d.reference else [],
                "reference_stretch": d.reference.stretch if d.reference else []}
        out: SimReview = (await self._agent(SimReview, SIM_REVIEW_PROMPT).ainvoke({"messages": [{"role": "user", "content": json.dumps(view)}]}))["structured_response"]
        return Review(approved=True, extras=set(out.extras), reference_core_dropped=set(out.drop_core), reference_stretch_added=set(out.add_stretch))


# ------------------------------------------------------------------ matcher

class LabelMatch(BaseModel):
    label_id: str
    asked_as: str | None = Field(default=None, description="Question id (Q1...) that asks about this decision, if any")
    assumed_as: int | None = Field(default=None, description="Assumption index that records this decision visibly, if not asked")


class QuestionMatch(BaseModel):
    question_id: str
    label_id: str | None = Field(default=None, description="The labelled decision this question is about, or null if none")


class Matching(BaseModel):
    labels: list[LabelMatch]
    questions: list[QuestionMatch]


MATCH_PROMPT = """You grade an app builder's clarifying questions against hand-labelled decisions
that matter. A question matches a label if answering it settles that decision (wording may
differ). An assumption matches a label if it visibly records a choice for that decision.
Return one entry per label and one per question."""


@dataclass
class CaseResult:
    id: str
    kind: str
    fully_specified: bool
    labels: int
    asked: int
    asked_matching: int
    labels_asked: int
    labels_assumed: int
    labels_missed: list[str]
    unlabelled_questions: list[str]
    labels_offered: int = 0             # surfaced as a non-blocking choice with options
    questions: list[dict] = field(default_factory=list)
    sim: list[dict] = field(default_factory=list)
    ledger_entries: int = 0
    seconds: float = 0.0
    usd: float = 0.0
    error: str | None = None


async def run_case(case: dict, settings: Settings, profile: Profile) -> CaseResult:
    t0 = time.time()
    with tempfile.TemporaryDirectory() as td:
        tracer = Tracer(harness_dir=Path(td), phase="eval-intent")
        try:
            result: IntentResult = await draft_intent(case["turns"][0], settings=settings, tracer=tracer, profile=profile)
            sim = SimUser(case, settings, tracer)
            card, review = await run_plan(result, sim)
            asked = [c for r in result.rounds for c in r]
            offered = list(result.choices)
            extras = card.extras()
            assumptions = card.assumptions()
            labels = case["decisions_that_matter"]
            m = Matching(labels=[], questions=[QuestionMatch(question_id=c.id) for c in asked + offered])
            if labels or asked or offered or extras:
                model, mw = role_stack("verifier", settings, tracer)
                matcher = create_agent(model=model, tools=[], middleware=mw, system_prompt=MATCH_PROMPT, response_format=ToolStrategy(Matching))
                payload = {"labels": [{"id": l["id"], "topic": l["topic"], "why": l["why"]} for l in labels],
                           "questions": [{"id": c.id, "topic": c.topic, "question": c.question} for c in asked + offered] +
                                        [{"id": f"X{i + 1}", "topic": x.title, "question": f"Optional extra (opt-in): {x.statement}"} for i, x in enumerate(extras)],
                           "assumptions": [{"index": i, "title": a.title, "statement": a.statement} for i, a in enumerate(assumptions)]}
                m = (await matcher.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload, indent=1)}]}))["structured_response"]
            label_ids = {l["id"] for l in labels}
            asked_ids = {c.id for c in asked}
            offered_ids = {c.id for c in offered} | {f"X{i + 1}" for i in range(len(extras))}  # choices and opt-in extras
            q_to_label = {q.question_id: q.label_id for q in m.questions if q.label_id in label_ids}
            labels_asked = {lab for qid, lab in q_to_label.items() if qid in asked_ids} | \
                {l.label_id for l in m.labels if l.asked_as in asked_ids}
            labels_offered = ({lab for qid, lab in q_to_label.items() if qid in offered_ids} |
                              {l.label_id for l in m.labels if l.asked_as in offered_ids}) - labels_asked
            labels_assumed = {l.label_id for l in m.labels if l.assumed_as is not None} - labels_asked - labels_offered
            q_to_label = {q: l for q, l in q_to_label.items() if q in asked_ids}  # precision is about blocking questions
            # a "ledger" dry run: how many entries the plan would write
            from .intent import apply_plan
            from .ledger import Ledger
            led = Ledger(Path(td) / "intent")
            apply_plan(led, card, review, Path(td) / "acceptance")
            return CaseResult(
                id=case["id"], kind=case["kind"], fully_specified=case["fully_specified"], labels=len(labels),
                asked=len(asked), asked_matching=len(q_to_label), labels_asked=len(labels_asked & label_ids),
                labels_assumed=len(labels_assumed & label_ids), labels_offered=len(labels_offered & label_ids),
                labels_missed=sorted(label_ids - labels_asked - labels_assumed - labels_offered),
                unlabelled_questions=[f"{c.id}: {c.question}" for c in asked if c.id not in q_to_label],
                questions=[{"id": c.id, "topic": c.topic, "question": c.question, "reversibility": c.reversibility,
                            "judged": (result.judgments.get(c.id).reason if result.judgments.get(c.id) else None)} for c in asked],
                sim=sim.log, ledger_entries=len(led.entries), seconds=round(time.time() - t0, 1), usd=round(tracer.run_cost(), 5),
            )
        except Exception as e:
            return CaseResult(id=case["id"], kind=case["kind"], fully_specified=case["fully_specified"], labels=len(case["decisions_that_matter"]),
                              asked=0, asked_matching=0, labels_asked=0, labels_assumed=0, labels_missed=[], unlabelled_questions=[],
                              seconds=round(time.time() - t0, 1), usd=round(tracer.run_cost(), 5), error=f"{type(e).__name__}: {e}")


def summarize(results: list[CaseResult]) -> dict:
    ok = [r for r in results if not r.error]
    # Edit sequences carry labels for later turns; this eval runs turn 1 only, so they're
    # reported separately and measured by the multi-turn eval (Phase 6).
    labelled = [r for r in ok if not r.fully_specified and r.kind != "edit_sequence"]
    specified = [r for r in ok if r.fully_specified]
    total_labels = sum(r.labels for r in labelled)
    total_asked = sum(r.asked for r in ok)
    return {
        "cases": len(results), "errors": len(results) - len(ok),
        "question_recall": round(sum(r.labels_asked for r in labelled) / total_labels, 3) if total_labels else None,
        "decision_recall": round(sum(r.labels_asked + r.labels_offered for r in labelled) / total_labels, 3) if total_labels else None,
        "visible_coverage": round(sum(r.labels_asked + r.labels_offered + r.labels_assumed for r in labelled) / total_labels, 3) if total_labels else None,
        "question_precision": round(sum(r.asked_matching for r in labelled) / max(1, sum(r.asked for r in labelled)), 3),
        "fp_question_rate_specified": round(sum(1 for r in specified if r.asked > 0) / len(specified), 3) if specified else None,
        "questions_on_specified": sum(r.asked for r in specified),
        "avg_questions_per_case": round(total_asked / len(ok), 2) if ok else None,
        "usd_total": round(sum(r.usd for r in results), 4),
        "usd_per_case": round(sum(r.usd for r in results) / max(1, len(results)), 4),
    }


async def main_async(args) -> int:
    settings = Settings.load()
    settings.ablate = [a for a in (args.ablate or "").split(",") if a]
    if args.set == "holdout":
        verify_holdout()  # read nothing until the recorded hash matches
        src = HOLDOUT_DIR
    else:
        src = REPO_ROOT / "evals" / args.set
    cases = [json.loads(p.read_text()) for p in sorted(src.glob("*.json")) if not p.name.startswith("MANIFEST")]
    if args.only:
        cases = [c for c in cases if c["id"] in args.only.split(",")]
    if args.limit:
        cases = cases[: args.limit]
    profile = Profile(kind=args.profile)
    sem = asyncio.Semaphore(args.concurrency)

    async def one(c):
        async with sem:
            r = await run_case(c, settings, profile)
            flag = "ERR" if r.error else f"asked {r.asked} · labels {r.labels_asked}/{r.labels} asked, {r.labels_offered} offered, {r.labels_assumed} assumed · ${r.usd:.4f}"
            print(f"  {r.id:8} {r.kind:13} {flag}" + (f"  {r.error[:160]}" if r.error else ""), flush=True)
            return r

    print(f"intent eval · set={args.set} · {len(cases)} cases · intent={settings.for_role('intent').model} · judge/matcher={settings.for_role('verifier').model}")
    results = await asyncio.gather(*(one(c) for c in cases))
    summary = summarize(list(results))
    models = {r: settings.for_role(r).model for r in ("intent", "verifier")}
    out_dir = REPO_ROOT / "evals" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"-ablate-{'+'.join(settings.ablate)}" if settings.ablate else ""
    out = out_dir / f"intent-{args.set}{tag}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps({"set": args.set, "models": models, "profile": args.profile, "ablate": settings.ablate, "summary": summary,
                               "cases": [asdict(r) for r in results]}, indent=2))
    print(json.dumps({"models": models, **summary}, indent=2))
    print(f"written: {out.relative_to(REPO_ROOT)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="optimisation", choices=["optimisation", "holdout"])
    ap.add_argument("--only")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--profile", default="developer", choices=["developer", "product"])
    ap.add_argument("--ablate", help="comma-separated components to turn off: behavior_test, same_family_judge")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
