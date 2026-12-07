"""Intent stage with scripted models: behavior test routing, plan application, contract."""
import asyncio
import json

from appbuilder.config import Settings
from appbuilder.intent import Answer, PlanCard, Review, apply_plan, draft_intent, run_plan
from appbuilder.ledger import Ledger
from appbuilder.trace import Tracer
from fake import ScriptedModel, ai, call

DRAFT = {
    "goal": "Team habit tracker",
    "stated": [{"title": "Track habits", "statement": "Given a signed-in user, when they add a habit, then it appears in their list", "category": "feature", "reversibility": "reversible"}],
    "candidates": [
        {"id": "Q1", "topic": "who can see whose habits", "question": "Who can see each member's habits?",
         "options": [{"label": "Whole team", "implies": ["B sees A's habits"]}, {"label": "Only yourself", "implies": ["B never sees A's habits"]}],
         "recommended": 0, "reversibility": "irreversible", "category": "privacy"},
        {"id": "Q2", "topic": "sort order", "question": "How should habits be sorted?",
         "options": [{"label": "Newest first", "implies": ["list ordered by created desc"]}, {"label": "A-Z", "implies": ["list ordered by name"]}],
         "recommended": 0, "reversibility": "reversible", "category": "design"},
        {"id": "Q3", "topic": "payments", "question": "Charge for premium?",
         "options": [{"label": "No", "implies": []}, {"label": "Stripe subscription", "implies": ["checkout grants premium"]}],
         "recommended": 0, "reversibility": "irreversible", "category": "feature"},
    ],
    "assumptions": [{"title": "Persistence", "statement": "Habits survive reload", "category": "behavior", "reversibility": "reversible", "source": "default"}],
    "extras": [{"title": "Dark mode", "statement": "Theme toggle", "why": "night use"}],
    "design_directions": [{"name": "Calm utility", "description": "dense", "palette": "greys", "type_hint": "Inter"},
                          {"name": "Playful", "description": "rounded", "palette": "bright", "type_hint": "Nunito"}],
    "reference": None,
    "required_keys": [{"feature": "Weekly email digest", "env_var": "RESEND_API_KEY", "provider": "Resend"}],
    "contract": {"routes": [{"path": "/habits", "purpose": "list", "auth_required": True}],
                 "elements": [{"route": "/habits", "testid": "habit-add", "role": "button", "name": "Add habit"}],
                 "seed_users": [{"label": "owner", "email": "a@example.test", "password": "pw-aaaaaaa1"}]},
}
JUDGMENTS = {"judgments": [
    {"id": "Q1", "in_scope": True, "distinguishable": True, "reason": "access rules differ"},
    {"id": "Q2", "in_scope": True, "distinguishable": False, "reason": "presentation only"},
    {"id": "Q3", "in_scope": False, "distinguishable": True, "reason": "adds payments nobody asked for"},
]}


def _draft(tmp_path):
    intent_m = ScriptedModel(script=[ai("", call("IntentDraft", **DRAFT))])
    judge_m = ScriptedModel(script=[ai("", call("Judgments", **JUDGMENTS))])
    tracer = Tracer(harness_dir=tmp_path)
    return asyncio.run(draft_intent("build me a habit tracker for my team", settings=Settings(), tracer=tracer,
                                    intent_model=intent_m, judge_model=judge_m)), judge_m


def test_behavior_test_routes_candidates(tmp_path):
    result, judge_m = _draft(tmp_path)
    assert [c.id for r in result.rounds for c in r] == ["Q1"]          # only in-scope + distinguishable is asked
    assert [c.id for c in result.folded] == ["Q2"]                     # becomes a visible assumption
    assert [c.id for c in result.out_of_scope] == ["Q3"]               # becomes an opt-in extra
    judge_input = json.loads(judge_m.seen[0][-1].content)
    assert judge_input["request"].startswith("build me a habit tracker")
    assert all("question" not in d for d in judge_input["decisions"])  # the judge sees criteria, not framing


class Scripted:
    def __init__(self, review):
        self._review = review

    async def answer(self, c, round_no):
        return Answer(c, option=1)  # picks "Only yourself"

    async def review(self, card):
        return self._review


def test_apply_plan_writes_ledger_and_contract(tmp_path):
    result, _ = _draft(tmp_path)
    card, review = asyncio.run(run_plan(result, Scripted(Review(approved=True, extras={1}, design=1, rejected_assumptions={0}))))
    extras = card.extras()
    assert [x.title for x in extras] == ["Dark mode", "Payments"] and not card.answers[0].you_decide
    led = Ledger(tmp_path / "intent")
    made = apply_plan(led, card, review, tmp_path / "acceptance")
    by_title = {e.title: e for e in led.entries.values()}
    assert by_title["Track habits"].status == "approved" and by_title["Track habits"].source == "stated"
    assert by_title["Who can see whose habits"].status == "approved" and "Only yourself" in by_title["Who can see whose habits"].statement
    assert by_title["Persistence"].status == "rejected"                       # user rejected assumption a1
    assert by_title["Sort order"].status == "approved" and by_title["Sort order"].source == "default"
    assert by_title["Dark mode"].status == "rejected"                         # not picked
    assert by_title["Payments"].status == "approved" and by_title["Payments"].source == "expanded"  # picked x2
    assert by_title["Design: Playful"].status == "approved"
    assert any(e.category == "privacy" for e in led.entries.values())
    contract = json.loads((tmp_path / "acceptance" / "contract.json").read_text())
    assert contract["goal"] == "Team habit tracker" and contract["routes"][0]["path"] == "/habits"
    assert made["approved"] and made["rejected"]


def test_missing_key_defers_feature_and_privacy_default_added(tmp_path):
    result, _ = _draft(tmp_path)
    result.draft.stated.append(result.draft.stated[0].model_copy(update={"title": "Weekly email digest", "statement": "Every Monday each user gets a digest"}))
    card, review = asyncio.run(run_plan(result, Scripted(Review(approved=True))))
    led = Ledger(tmp_path / "intent2")
    apply_plan(led, card, review, tmp_path / "acc2")
    digest = next(e for e in led.entries.values() if e.title == "Weekly email digest")
    assert digest.status == "deferred" and "RESEND_API_KEY" in digest.deferred_reason
    led3 = Ledger(tmp_path / "intent3")
    apply_plan(led3, card, Review(approved=True, keys_provided={"RESEND_API_KEY"}), tmp_path / "acc3")
    assert next(e for e in led3.entries.values() if e.title == "Weekly email digest").status == "approved"
