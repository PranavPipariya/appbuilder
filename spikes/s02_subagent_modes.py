"""Spike 2: fork subagents see the parent conversation; isolated ones see only the task.
Both can return structured output (response_format) to the parent as JSON.
"""

import json

from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel

from _fake import ScriptedModel, ai, call

SECRET_CONTEXT = "user said earlier: habits reset at local midnight"


class IntentDraft(BaseModel):
    goal: str
    questions: list[str]


def structured_answer(goal):
    # ToolStrategy: the model answers by calling a tool named after the schema
    return lambda msgs: ai("", call("IntentDraft", goal=goal, questions=["who shares habits?"]))


fork_m = ScriptedModel(label="intent", script=[structured_answer("habit tracker")])
iso_m = ScriptedModel(label="builder", script=[ai("built")])
main_m = ScriptedModel(label="main", script=[
    ai("", call("task", description="draft the intent", subagent_type="intent")),
    ai("", call("task", description="build page", subagent_type="builder")),
    ai("done"),
])
from langchain.agents.structured_output import ToolStrategy

agent = create_deep_agent(
    model=main_m,
    subagents=[
        {"name": "intent", "description": "intent", "model": fork_m, "mode": "fork", "response_format": ToolStrategy(IntentDraft), "system_prompt": "You draft intent."},
        {"name": "builder", "description": "builder", "model": iso_m},
    ],
)
agent.invoke({"messages": [{"role": "user", "content": SECRET_CONTEXT}, {"role": "assistant", "content": "noted"}, {"role": "user", "content": "build a habit tracker"}]})

fork_saw = " ".join(str(m.content) for m in fork_m.seen[0])
iso_saw = " ".join(str(m.content) for m in iso_m.seen[0])
returned = [m.content for m in main_m.seen[1] if isinstance(m, ToolMessage)][-1]
print("fork saw parent context:", SECRET_CONTEXT in fork_saw, "| fork got its instructions:", "You draft intent." in fork_saw)
print("isolated saw parent context:", SECRET_CONTEXT in iso_saw, "| isolated human msgs:", [m.content for m in iso_m.seen[0] if isinstance(m, HumanMessage)])
print("structured return to parent:", returned)
try:
    parsed = IntentDraft.model_validate(json.loads(returned))
except Exception as e:
    parsed = None
    print("parse error:", e)
results = {
    "fork sees the parent conversation": SECRET_CONTEXT in fork_saw,
    "fork receives its own instructions": "You draft intent." in fork_saw,
    "isolated sees only the task": SECRET_CONTEXT not in iso_saw and "build page" in iso_saw,
    "structured result returns as JSON": parsed is not None and parsed.goal == "habit tracker",
}
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
