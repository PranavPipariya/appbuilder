"""The plan's consistency check: the user's own priorities settle contradictions; real clashes get asked."""
import asyncio

from appbuilder.intent import (Answer, Assumption, Candidate, ConsistencyReport, IntentDraft, IntentResult, Option,
                               PlanCard, PlanConflict, Requirement, Review, UIContract, apply_plan, resolve_conflicts, run_plan)
from appbuilder.ledger import Ledger
from appbuilder.workspace import Project

JOIN = Candidate(id="Q1", topic="who can join a room", question="Who can join?", recommended=0, reversibility="irreversible",
                 options=[Option(label="Anyone with the link, no account needed", implies=["a visitor without an account can join by link"]),
                          Option(label="Only signed-in users", implies=["joining requires sign in"])])


def _card():
    draft = IntentDraft(goal="tic tac toe", stated=[Requirement(title="Create a room", statement="A signed-in user creates a room"),
                                                     Requirement(title="Play live", statement="Moves show instantly")],
                        assumptions=[Assumption(title="Accounts required", statement="You must sign in before you can create or join a room"),
                                     Assumption(title="Empty state", statement="No rooms yet message")],
                        candidates=[JOIN], extras=[], design_directions=[], contract=UIContract(routes=[], elements=[]))
    result = IntentResult(draft=draft, judgments={}, rounds=[[JOIN]], folded=[])
    return PlanCard(result=result, answers=[Answer(JOIN, option=0)])


def test_assumption_that_contradicts_an_answer_is_reworded_and_used():
    card = _card()
    ask = resolve_conflicts(card, ConsistencyReport(conflicts=[PlanConflict(
        items=["Q1", "A1"], problem="Joining by link needs no account, but A1 says you must sign in to join",
        resolution="rewrite", target="A1", new_statement="Sign in to create a room; joining by link needs no account")]))
    assert ask == [] and card.assumptions()[0].statement == "Sign in to create a room; joining by link needs no account"
    assert len(card.assumptions()) == 2                                  # the rest are untouched


def test_the_checker_cannot_overrule_the_user():
    card = _card()
    ask = resolve_conflicts(card, ConsistencyReport(conflicts=[PlanConflict(
        items=["Q1", "A1"], problem="x", resolution="rewrite", target="Q1", new_statement="Only signed-in users",
        question="Should joining need an account?", options=["No, anyone with the link", "Yes, sign in first"])]))
    assert card.fixes == [] and len(ask) == 1                             # aimed at the user's answer → asked, not applied
    assert resolve_conflicts(_card(), ConsistencyReport(conflicts=[PlanConflict(
        items=["S1", "S2"], problem="y", resolution="drop", target="S2")])) == []   # same priority, no question → nothing silent


def test_drop_and_ask_flow_through_run_plan_to_the_ledger(tmp_path):
    asked = []

    class User:
        async def answer(self, c, n):
            asked.append(c.question)
            return Answer(c, option=0)

        async def review(self, card):
            return Review(approved=True)

    async def checker(card):
        return ConsistencyReport(conflicts=[
            PlanConflict(items=["Q1", "A1"], problem="A1 contradicts your answer", resolution="drop", target="A1"),
            PlanConflict(items=["S1", "S2"], problem="two of your asks clash", resolution="ask",
                         question="Should moves wait for both players?", options=["Yes", "No"])])

    card = _card()
    card, review = asyncio.run(run_plan(card.result, User(), checker=checker))
    assert asked == ["Who can join?", "Should moves wait for both players?"]
    assert [a.title for a in card.assumptions()] == ["Empty state"]
    p = Project.create("ttt", root=tmp_path)
    led = Ledger(p.harness / "intent")
    apply_plan(led, card, review, p.harness / "acceptance")
    titles = {e.title for e in led.by_status("approved")}
    assert "Accounts required" not in titles and "Empty state" in titles


def test_a_failed_check_never_blocks_planning():
    class User:
        async def answer(self, c, n):
            return Answer(c, option=0)

        async def review(self, card):
            return Review(approved=True)

    async def broken(card):
        raise TimeoutError
    card, _ = asyncio.run(run_plan(_card().result, User(), checker=broken))
    assert card.fixes[0].action == "note" and "didn't run" in card.fixes[0].because
