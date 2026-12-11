"""The intent stage (brief §5): from what the user typed to an approved ledger + UI contract.

Pipeline (all harness-driven, so asking is a stage of the harness, not a model's whim):
1. The intent agent drafts an `IntentDraft`: stated requirements, candidate questions
   (each option carries the acceptance criteria it would imply), assumptions, opt-in
   extras, 2-3 design directions, a reference expansion for "like X", required API keys,
   and the UI contract.
2. The behavior test (§5.4, adapted from CONTRA) runs as a separate call on a different
   model family. It sees only each question's competing criteria and judges whether some
   test could pass for one and fail for the other. Only distinguishable questions are asked;
   the rest become visible, editable assumptions. Irreversible questions come first.
3. A plan card collects answers through an `Answerer` (the terminal UI, or the simulated
   user in evals). Plan mode never times out.
4. `apply_plan` writes approved, rejected and deferred entries to the ledger (typed
   operations only) and freezes the contract to /acceptance/contract.json.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from .config import Profile, Settings
from .ledger import Category, Ledger, Reversibility
from .models import role_stack
from .trace import Tracer

# ------------------------------------------------------------------ schemas


class Option(BaseModel):
    label: str = Field(description="Short answer, e.g. 'Team members see each other's habits'")
    implies: list[str] = Field(description="Acceptance criteria (Given/When/Then, concrete) that this answer would add or change")


class Candidate(BaseModel):
    id: str = Field(description="Q1, Q2, ...")
    topic: str = Field(description="What the decision is about, e.g. 'who can see whose habits'")
    question: str = Field(description="The question as the user would read it, in their vocabulary")
    options: list[Option] = Field(description="2-4 plausible answers, most likely first")
    recommended: int = Field(default=0, description="Index of the recommended option")
    reversibility: Reversibility = Field(description="irreversible = data model, tenancy/sharing, auth model, payments, deploy target, destructive migration")
    category: Category = "behavior"


class Requirement(BaseModel):
    title: str
    statement: str = Field(description="Given/When/Then with concrete data where possible")
    category: Category = "feature"
    reversibility: Reversibility = "reversible"


class Assumption(Requirement):
    source: Literal["default", "inferred"] = "default"


class Extra(BaseModel):
    title: str
    statement: str
    why: str = Field(description="One line on why the user might want it")


class DesignDirection(BaseModel):
    name: str = Field(description="Evocative two-word name, e.g. 'Calm utility'")
    description: str
    palette: str = Field(description="e.g. 'neutral greys, one indigo accent'")
    type_hint: str = Field(description="e.g. 'Inter, dense tables'")


class ReferenceExpansion(BaseModel):
    reference: str = Field(description="The product named, e.g. 'Trello'")
    core: list[str] = Field(description="Archetypal features the user most likely means")
    stretch: list[str] = Field(description="Features of the reference the user may not mean")


class RequiredKey(BaseModel):
    feature: str
    env_var: str
    provider: str


class ContractRoute(BaseModel):
    path: str
    purpose: str
    auth_required: bool = True


class ContractElement(BaseModel):
    route: str
    testid: str = Field(description="kebab-case data-testid")
    role: str = Field(description="ARIA role: button, textbox, link, list, listitem, heading, checkbox, ...")
    name: str = Field(description="Accessible name / label text")


class SeedUser(BaseModel):
    label: str = Field(description="e.g. 'owner', 'member', 'other user'")
    email: str
    password: str


class UIContract(BaseModel):
    routes: list[ContractRoute]
    elements: list[ContractElement]
    seed_users: list[SeedUser] = Field(default_factory=list)


class IntentDraft(BaseModel):
    goal: str = Field(description="One line")
    stated: list[Requirement] = Field(description="Requirements the user actually stated, as testable statements")
    candidates: list[Candidate] = Field(description="Every open decision a reasonable builder would face, with 2-4 options each")
    assumptions: list[Assumption] = Field(description="Unstated-but-obvious expectations and sensible defaults")
    extras: list[Extra] = Field(default_factory=list, description="Optional features the user didn't ask for (never built unless picked)")
    design_directions: list[DesignDirection] = Field(description="2-3 distinct named directions")
    reference: ReferenceExpansion | None = None
    required_keys: list[RequiredKey] = Field(default_factory=list)
    contract: UIContract


class Judgment(BaseModel):
    id: str
    in_scope: bool = Field(description="True if the request as typed can't be built without settling this; False if an option merely adds a feature the user never asked for")
    distinguishable: bool = Field(description="True if some test would pass for an app built to one option and fail for an app built to another")
    reason: str


class Judgments(BaseModel):
    judgments: list[Judgment]


# ------------------------------------------------------------------ prompts

INTENT_PROMPT = """You are the intent analyst of an app builder. The user typed a request for a
full-stack web app (Next.js App Router + Postgres/Drizzle + Better Auth email/password; optional
background jobs, realtime, uploads, Stripe test-mode payments, email). Your job is to work out
what they actually want, and make every decision visible. You never write code.

Produce an IntentDraft:
- `stated`: only what the user actually said, rewritten as testable statements. Never list the
  platform or stack (Next.js, Postgres, "a full-stack web app") as a requirement: the user didn't
  say it and it isn't testable behavior.
- `candidates`: every OPEN decision a careful builder would face that the user didn't settle.
  Think about: who the users are and how they get accounts; who can see/edit what (tenancy,
  sharing); the core data model; what each named feature means precisely (rules, limits,
  time zones, edge cases); what a referenced product ("like Notion") contributes; payments,
  email, uploads, integrations. For each, give 2-4 plausible options, and for EACH option the
  concrete acceptance criteria it implies. Mark irreversible decisions honestly. Only include
  decisions INSIDE the scope of what was asked: "should we add payments / realtime / uploads /
  reminders / a mobile app?" is not an open decision unless the request implies that feature —
  put such ideas in `extras`. A separate test decides which candidates are worth asking.
- `assumptions`: unstated-but-obvious expectations (persistence across reloads, validation,
  empty states, mobile-friendly) and sensible defaults. Include a privacy requirement
  ("users only see their own data", or the sharing rule if sharing was stated) unless the
  request makes data explicitly public.
- `extras`: 0-4 genuinely useful optional features (never built unless the user picks them).
- `design_directions`: 2-3 distinct named directions with palette and type hints.
- `reference`: if the user names another product, expand it into core vs stretch features.
- `required_keys`: external third-party API keys a core feature would truly need (e.g. Stripe,
  OpenAI, Google OAuth, Twilio). NEVER list keys for features the built-in harness kits already
  provide locally with zero external keys: file/image uploads (built-in S3), transactional email
  (built-in SMTP/Mailpit), realtime updates (built-in SSE/Postgres), background jobs, or
  email/password auth. NEVER list keys for optional `extras`. Never invent key values.
- `contract`: the UI contract the checks will be written against: every route (with whether
  it requires sign-in), the key interactive elements per route (kebab-case data-testid, ARIA
  role, accessible name), and 2 seed users (owner + other user) with test passwords.
  Use /sign-up and /sign-in for auth when accounts exist.
{profile}"""

JUDGE_PROMPT = """You are the behavior test of an app builder. You get the user's request and, for
each open decision, only the acceptance criteria implied by each possible answer. For each
decision judge two things independently:

1. in_scope: must the builder settle this to build exactly what the request asks for? If the
   decision is really "add feature X or not" and the request never mentions or implies X
   (payments, realtime, uploads, reminders/notifications, email, PWA/offline, background jobs,
   integrations, analytics…), it is NOT in scope: it's an optional extra.
2. distinguishable: would the answers produce OBSERVABLY DIFFERENT apps? Is there a concrete
   test (UI flow, HTTP request, database state) that passes for an app built to one answer and
   fails for one built to another? Cosmetic or internal differences (colours, copy, layout, sort
   order, library choice) are NOT distinguishable. Access rules, data models, flows and business
   rules ARE.

Return one judgment per decision id."""


# ------------------------------------------------------------------ pipeline


@dataclass
class IntentResult:
    draft: IntentDraft
    judgments: dict[str, Judgment]
    rounds: list[list[Candidate]]           # blocking questions: irreversible, in scope, distinguishable; ≤4 per round
    folded: list[Candidate]                 # in scope but not distinguishable → visible assumptions
    out_of_scope: list[Candidate] = field(default_factory=list)  # feature ideas → opt-in extras
    choices: list[Candidate] = field(default_factory=list)       # reversible + distinguishable → shown with options, default = recommended
    cost_usd: float = 0.0


_TOPIC = re.compile(r'"topic"\s*:\s*"([^"]{3,80})"')


async def _stream_structured(agent, content: str, on_progress=None):
    """Run a structured-output agent while streaming, reporting tokens and decisions as they appear."""
    buf, thought, result = "", "", None
    async for mode, chunk in agent.astream({"messages": [{"role": "user", "content": content}]}, stream_mode=["messages", "values"]):
        if mode == "messages":
            msg = chunk[0]
            for tc in getattr(msg, "tool_call_chunks", None) or []:
                buf += tc.get("args") or ""
            content_ = getattr(msg, "content", None)
            if isinstance(content_, str):
                buf += content_
            elif isinstance(content_, list):
                for b in content_:
                    if isinstance(b, dict) and b.get("type") in ("reasoning", "thinking"):
                        thought += b.get("reasoning") or b.get("thinking") or b.get("text") or ""
            thought += (getattr(msg, "additional_kwargs", {}) or {}).get("reasoning_content") or ""
            if on_progress:
                if buf:
                    on_progress("drafting", tokens=(len(buf) + len(thought)) // 4, found=_TOPIC.findall(buf))
                elif thought:
                    tail = re.sub(r"[*#`_>]+", "", " ".join(thought.split()))[-90:]
                    on_progress("thinking", tokens=len(thought) // 4, found=[], glimpse=tail)
        elif mode == "values":
            result = chunk
    return result["structured_response"]


def _structured(model: BaseChatModel, middleware: list, schema: type[BaseModel], system: str):
    return create_agent(model=model, tools=[], middleware=middleware, system_prompt=system, response_format=ToolStrategy(schema))


async def draft_intent(
    request: str,
    *,
    settings: Settings,
    tracer: Tracer,
    profile: Profile | None = None,
    ledger: Ledger | None = None,
    history: list[str] | None = None,
    intent_model: BaseChatModel | None = None,
    judge_model: BaseChatModel | None = None,
    max_per_round: int = 4,
    on_progress=None,
) -> IntentResult:
    """Run the intent agent, then the behavior test, and plan the question rounds."""
    profile_line = ""
    if profile:
        profile_line = {
            "developer": "\nThe user is a developer: technical options are fine in questions.",
            "product": "\nThe user is a product builder: phrase questions and options in product terms, no jargon.",
            "custom": f"\nHow the user wants to work: {profile.note}",
        }[profile.kind]
    model, mw = role_stack("intent", settings, tracer, model_override=intent_model)
    from .skills import guidance
    know_how = guidance(" ".join([request, *(history or [])]), "planner", "planning")
    system = INTENT_PROMPT.format(profile=profile_line) + (
        f"\n\n## Skills that apply to this request (follow them)\n{know_how}" if know_how else "")
    agent = _structured(model, mw, IntentDraft, system)
    context = []
    if history:
        context.append("Earlier in this conversation the user said:\n" + "\n".join(f"- {h}" for h in history))
    if ledger is not None and ledger.entries:
        context.append("Current intent ledger (already decided; don't re-ask):\n" + ledger.render())
    msg = "\n\n".join([*context, f"The user's request:\n{request}"])
    start = tracer.run_cost()
    if on_progress:
        on_progress("reading", tokens=0, found=[])
    draft: IntentDraft = await _stream_structured(agent, msg, on_progress)
    if on_progress:
        on_progress("judging", tokens=0, found=[c.topic for c in draft.candidates])

    judgments: dict[str, Judgment] = {}
    if draft.candidates and not settings.off("behavior_test"):
        judge_role = "intent" if settings.off("same_family_judge") else "verifier"
        jmodel, jmw = role_stack(judge_role, settings, tracer, model_override=judge_model)
        judge = _structured(jmodel, jmw, Judgments, JUDGE_PROMPT)
        payload = {"request": request,
                   "decisions": [{"id": c.id, "answers": [{"answer": i, "criteria": o.implies} for i, o in enumerate(c.options)]} for c in draft.candidates]}
        out: Judgments = (await judge.ainvoke({"messages": [{"role": "user", "content": json.dumps(payload, indent=1)}]}))["structured_response"]
        judgments = {j.id: j for j in out.judgments}

    def verdict(c: Candidate) -> str:
        j = judgments.get(c.id)
        if j is None:
            return "ask"  # unjudged: asking is the safe side
        if not j.in_scope:
            return "extra"
        return "ask" if j.distinguishable else "assume"

    worth = [c for c in draft.candidates if verdict(c) == "ask"]
    folded = [c for c in draft.candidates if verdict(c) == "assume"]
    out_of_scope = [c for c in draft.candidates if verdict(c) == "extra"]
    # Brief §5.4: irreversible decisions wait for the user; reversible ones resolve to the recommended
    # default without blocking (shown on the card as changeable choices). The ablation asks both.
    if settings.off("reversible_defaults"):
        ask, choices = worth, []
    else:
        ask = [c for c in worth if c.reversibility == "irreversible"]
        choices = [c for c in worth if c.reversibility != "irreversible"]
    rounds = [ask[i:i + max_per_round] for i in range(0, len(ask), max_per_round)]
    return IntentResult(draft=draft, judgments=judgments, rounds=rounds, folded=folded, out_of_scope=out_of_scope,
                        choices=choices, cost_usd=tracer.run_cost() - start)


# ------------------------------------------------------------------ answers and review


@dataclass
class Answer:
    candidate: Candidate
    option: int | None = None          # chosen option index
    free_text: str | None = None       # custom answer
    you_decide: bool = False           # → recommended option, recorded as a default

    @property
    def label(self) -> str:
        if self.free_text:
            return self.free_text
        idx = self.candidate.recommended if (self.you_decide or self.option is None) else self.option
        idx = max(0, min(idx, len(self.candidate.options) - 1))
        return self.candidate.options[idx].label

    @property
    def criteria(self) -> list[str]:
        if self.free_text:
            return [self.free_text]
        idx = self.candidate.recommended if (self.you_decide or self.option is None) else self.option
        idx = max(0, min(idx, len(self.candidate.options) - 1))
        return self.candidate.options[idx].implies


@dataclass
class Review:
    approved: bool = True
    choices: dict[str, int | str] = field(default_factory=dict)  # candidate id → option index or free text
    extras: set[int] = field(default_factory=set)               # indexes of extras picked
    design: int = 0                                             # chosen design direction
    rejected_assumptions: set[int] = field(default_factory=set)
    edited_assumptions: dict[int, str] = field(default_factory=dict)
    reference_core_dropped: set[int] = field(default_factory=set)
    reference_stretch_added: set[int] = field(default_factory=set)
    keys_provided: set[str] = field(default_factory=set)        # env var names the user supplied


class Answerer(Protocol):
    async def answer(self, candidate: Candidate, round_no: int) -> Answer: ...
    async def review(self, card: "PlanCard") -> Review: ...


@dataclass
class PlanFix:
    target: str          # S<n> stated requirement · A<n> assumption (1-based, as shown on the card)
    action: str          # "rewrite" | "drop"
    statement: str       # the new wording (rewrite) or "" (drop)
    because: str         # one plain sentence the user reads on the card


@dataclass
class PlanCard:
    result: IntentResult
    answers: list[Answer]
    fixes: list[PlanFix] = field(default_factory=list)

    def fix_for(self, target: str) -> PlanFix | None:
        return next((f for f in self.fixes if f.target == target), None)

    def stated(self) -> list[Requirement]:
        """What the user asked for, after consistency fixes (dropped items removed, rewrites applied)."""
        out = []
        for i, r in enumerate(self.draft.stated, 1):
            f = self.fix_for(f"S{i}")
            if f and f.action == "drop":
                continue
            out.append(r.model_copy(update={"statement": f.statement}) if f else r)
        return out

    @property
    def draft(self) -> IntentDraft:
        return self.result.draft

    def extras(self) -> list[Extra]:
        """The draft's extras plus out-of-scope candidates turned into opt-in features (none preselected)."""
        out = list(self.draft.extras)
        for c in self.result.out_of_scope:
            richest = max(c.options, key=lambda o: len(o.implies))
            out.append(Extra(title=c.topic.capitalize(), statement=f"{richest.label}. " + " ".join(richest.implies),
                             why=f"outside what you asked for; picking it adds: {richest.label}"))
        return out

    def raw_assumptions(self) -> list[Assumption]:
        """The draft's assumptions plus every question that wasn't asked (folded by the behavior test)."""
        out = list(self.draft.assumptions)
        for c in self.result.folded:
            o = c.options[max(0, min(c.recommended, len(c.options) - 1))]
            out.append(Assumption(title=c.topic.capitalize(), statement=f"{o.label}. " + " ".join(o.implies),
                                  category=c.category, reversibility=c.reversibility, source="default"))
        return out

    def assumptions(self) -> list[Assumption]:
        """Assumptions after consistency fixes: a contradicted one is dropped or reworded to agree."""
        out = []
        for i, a in enumerate(self.raw_assumptions(), 1):
            f = self.fix_for(f"A{i}")
            if f and f.action == "drop":
                continue
            out.append(a.model_copy(update={"statement": f.statement}) if f else a)
        return out


class PlanConflict(BaseModel):
    items: list[str] = Field(description="Keys of the items that contradict each other, e.g. ['Q1', 'A3']")
    problem: str = Field(description="One plain sentence: what contradicts what")
    resolution: Literal["rewrite", "drop", "ask"] = Field(
        description="rewrite or drop the LOWER-priority item so it agrees; ask only when two of the user's own items conflict")
    target: str = Field(default="", description="Key of the item to rewrite or drop (the lowest-priority one)")
    new_statement: str = Field(default="", description="For rewrite: the target's new wording, consistent with the others")
    question: str = Field(default="", description="For ask: the question to put to the user, in their words")
    options: list[str] = Field(default_factory=list, description="For ask: 2-3 short answers")


class ConsistencyReport(BaseModel):
    conflicts: list[PlanConflict] = Field(default_factory=list)


CONSISTENCY_PROMPT = """You check a plan for an app before the user approves it. Items are keyed:
- Q<n>: the user's answers to questions (highest priority: the user chose these)
- S<n>: what the user asked for (their request, as requirements)
- C<n>: choices made for the user (reversible defaults)
- A<n>: assumptions the planner added (lowest priority)

Find only REAL contradictions: two items that can't both be true in the same app (e.g. "anyone with the
link can join without an account" vs "you must sign in before you can join"), or an item that quietly
undoes the user's answer. Ignore overlaps, duplicates that agree, and style differences.

For each one, fix the LOWEST-priority item (A below C below S below Q): rewrite it so it agrees with the
higher one (keep whatever part still applies, e.g. "Sign in to create a room; joining by link needs no
account"), or drop it if nothing of it survives. Only if two items of the SAME top priority conflict
(Q vs Q, S vs S, Q vs S), use resolution=ask with one short question and 2-3 options. Return no conflicts
if there are none; most plans have none."""

_PRIORITY = {"Q": 4, "S": 3, "C": 2, "A": 1}


def plan_items(card: PlanCard) -> dict[str, str]:
    d, items = card.draft, {}
    for i, a in enumerate(card.answers, 1):
        items[f"Q{i}"] = f"{a.candidate.topic}: {a.label}. " + " ".join(a.criteria)
    for i, r in enumerate(d.stated, 1):
        items[f"S{i}"] = f"{r.title}: {r.statement}"
    for i, c in enumerate(card.result.choices, 1):
        o = c.options[max(0, min(c.recommended, len(c.options) - 1))]
        items[f"C{i}"] = f"{c.topic}: {o.label}. " + " ".join(o.implies)
    for i, a in enumerate(card.raw_assumptions(), 1):
        items[f"A{i}"] = f"{a.title}: {a.statement}"
    return items


def resolve_conflicts(card: PlanCard, report: ConsistencyReport) -> list[PlanConflict]:
    """Apply what the harness may decide on its own; return what has to be asked. The harness, not the
    checker, enforces priority: a fix aimed at a higher-priority item becomes a question."""
    items, to_ask = plan_items(card), []
    for c in report.conflicts:
        keys = [k for k in c.items if k in items]
        if len(keys) < 2:
            continue
        lowest = min(keys, key=lambda k: _PRIORITY.get(k[0], 0))
        top = max(_PRIORITY.get(k[0], 0) for k in keys)
        fixable = c.resolution in ("rewrite", "drop") and c.target == lowest and _PRIORITY.get(lowest[0], 0) < top \
            and lowest[0] in ("S", "A") and not card.fix_for(lowest)
        if fixable and (c.resolution == "drop" or c.new_statement.strip()):
            card.fixes.append(PlanFix(lowest, c.resolution, c.new_statement.strip(), c.problem.strip()))
        elif c.question and len(c.options) >= 2:
            to_ask.append(c)
    return to_ask


async def check_consistency(card: PlanCard, *, settings: Settings, tracer: Tracer, model: BaseChatModel | None = None) -> ConsistencyReport:
    m, mw = role_stack("verifier", settings, tracer, model_override=model, trace_role="plan-check")
    agent = _structured(m, mw, ConsistencyReport, CONSISTENCY_PROMPT)
    body = "\n".join(f"{k}: {v}" for k, v in plan_items(card).items())
    return (await agent.ainvoke({"messages": [{"role": "user", "content": body}]}))["structured_response"]


async def run_plan(result: IntentResult, answerer: Answerer, *, checker=None) -> tuple[PlanCard, Review]:
    """Ask the blocking questions, check the whole plan for contradictions (fixing what the user's own
    priorities settle, asking about the rest), then show the plan card."""
    answers: list[Answer] = []
    for n, rnd in enumerate(result.rounds, 1):
        for c in rnd:
            answers.append(await answerer.answer(c, n))
    card = PlanCard(result=result, answers=answers)
    if checker is not None:
        try:
            for k, conflict in enumerate(resolve_conflicts(card, await checker(card)), 1):
                q = Candidate(id=f"K{k}", topic=conflict.problem[:80], question=conflict.question,
                              options=[Option(label=o, implies=[o]) for o in conflict.options[:3]],
                              recommended=0, reversibility="irreversible", category="behavior")
                card.answers.append(await answerer.answer(q, len(result.rounds) + 1))
        except Exception as e:  # a failed check must never block planning; say so on the card instead
            card.fixes.append(PlanFix("", "note", "", f"consistency check didn't run ({type(e).__name__})"))
    review = await answerer.review(card)
    for c in result.choices:  # non-blocking choices: the recommended default unless the user changed it on the card
        picked = review.choices.get(c.id)
        if isinstance(picked, int):
            card.answers.append(Answer(c, option=picked))
        elif isinstance(picked, str) and picked:
            card.answers.append(Answer(c, free_text=picked))
        else:
            card.answers.append(Answer(c, option=c.recommended, you_decide=True))
    return card, review


# ------------------------------------------------------------------ apply to the ledger


def apply_plan(ledger: Ledger, card: PlanCard, review: Review, acceptance_dir: Path) -> dict[str, Any]:
    """Write the approved plan to the ledger through typed operations; freeze the contract."""
    d = card.draft
    made: dict[str, list[str]] = {"approved": [], "rejected": [], "deferred": []}

    def add(title, statement, *, source, category, reversibility, status="approved", reason=None, confidence=0.9):
        eid = ledger.propose(title=title, statement=statement, source=source, category=category,
                             reversibility=reversibility, confidence=confidence, by="intent")
        if status == "approved":
            ledger.set_status(eid, "approved", by="user")
        elif status in ("rejected", "deferred"):
            ledger.set_status(eid, status, by="user", reason=reason)
        made.setdefault(status, []).append(eid)
        return eid

    keys_missing = {k.env_var: k for k in d.required_keys if k.env_var not in review.keys_provided}

    def deferral(text: str) -> str | None:
        for k in keys_missing.values():
            if k.feature.lower() in text.lower() or k.provider.lower() in text.lower():
                return f"no {k.env_var} provided ({k.provider}); stubbed honestly until it is"
        return None

    for r in card.stated():
        why = deferral(r.title + " " + r.statement)
        add(r.title, r.statement, source="stated", category=r.category, reversibility=r.reversibility,
            status="deferred" if why else "approved", reason=why)
    for a in card.answers:
        src = "default" if a.you_decide else "stated"
        add(a.candidate.topic.capitalize(), f"{a.label}. " + " ".join(a.criteria), source=src,
            category=a.candidate.category, reversibility=a.candidate.reversibility,
            confidence=0.7 if a.you_decide else 0.95)
    for i, s in enumerate(card.assumptions()):
        statement = review.edited_assumptions.get(i, s.statement)
        status = "rejected" if i in review.rejected_assumptions else "approved"
        add(s.title, statement, source="stated" if i in review.edited_assumptions else s.source, category=s.category,
            reversibility=s.reversibility, status=status, reason="user rejected the assumption" if status == "rejected" else None,
            confidence=0.95 if i in review.edited_assumptions else 0.75)
    if not any(e.category == "privacy" for e in ledger.entries.values()):
        add("Users only see their own data", "Given user A's records, when user B lists or fetches them by id over the UI or /api, then none of A's records are returned",
            source="default", category="privacy", reversibility="irreversible")
    if d.reference:
        for i, f in enumerate(d.reference.core):
            add(f"{d.reference.reference}: {f}", f, source="inferred", category="feature", reversibility="reversible",
                status="rejected" if i in review.reference_core_dropped else "approved", reason="user unticked it")
        for i, f in enumerate(d.reference.stretch):
            add(f"{d.reference.reference}: {f}", f, source="expanded", category="feature", reversibility="reversible",
                status="approved" if i in review.reference_stretch_added else "rejected", reason="not selected")
    for i, x in enumerate(card.extras()):
        picked = i in review.extras
        why = deferral(x.title + " " + x.statement) if picked else None
        add(x.title, x.statement, source="expanded", category="feature", reversibility="reversible",
            status="deferred" if why else ("approved" if picked else "rejected"), reason=why or ("not picked" if not picked else None))
    if d.design_directions:
        dd = d.design_directions[max(0, min(review.design, len(d.design_directions) - 1))]
        add(f"Design: {dd.name}", f"{dd.description}. Palette: {dd.palette}. Type: {dd.type_hint}.", source="stated",
            category="design", reversibility="reversible")

    acceptance_dir.mkdir(parents=True, exist_ok=True)
    contract = d.contract.model_dump()
    contract["goal"] = d.goal
    contract["ledger_version"] = ledger.version
    (acceptance_dir / "contract.json").write_text(json.dumps(contract, indent=2))
    return made
