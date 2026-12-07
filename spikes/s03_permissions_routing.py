"""Spikes 3 + 4: per-subagent filesystem permissions and CompositeBackend routing.

Builder may write /app but not /acceptance, and can't read /hidden.
Verifier may write /acceptance and read /hidden, but not write /app.
Routes must land files in separate host directories.
"""

import tempfile
from pathlib import Path

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain_core.messages import ToolMessage

from _fake import ScriptedModel, ai, call

root = Path(tempfile.mkdtemp(prefix="s03-"))
dirs = {p: root / p for p in ("app", "intent", "acceptance", "hidden", "runs")}
for d in dirs.values():
    d.mkdir()
(dirs["hidden"] / "h.spec.ts").write_text("hidden variant")

backend = CompositeBackend(
    default=StateBackend(),
    routes={f"/{p}/": FilesystemBackend(root_dir=d, virtual_mode=True) for p, d in dirs.items()},
)

P = FilesystemPermission
builder_perms = [
    P(operations=["read", "write"], paths=["/app/**"]),
    P(operations=["read"], paths=["/intent/**", "/acceptance/**"]),
    P(operations=["read", "write"], paths=["/hidden/**", "/runs/**"], mode="deny"),
    P(operations=["write"], paths=["/**"], mode="deny"),
]
verifier_perms = [
    P(operations=["read"], paths=["/app/**", "/intent/**"]),
    P(operations=["read", "write"], paths=["/acceptance/**", "/hidden/**", "/runs/**"]),
    P(operations=["write"], paths=["/**"], mode="deny"),
]

builder_model = ScriptedModel(label="builder", script=[
    ai("", call("write_file", file_path="/app/page.tsx", content="export default 1"),
           call("write_file", file_path="/acceptance/a.spec.ts", content="tamper"),
           call("read_file", file_path="/hidden/h.spec.ts")),
    ai("builder done"),
])
verifier_model = ScriptedModel(label="verifier", script=[
    ai("", call("write_file", file_path="/acceptance/a.spec.ts", content="real check"),
           call("read_file", file_path="/hidden/h.spec.ts"),
           call("write_file", file_path="/app/page.tsx", content="verifier tamper")),
    ai("verifier done"),
])
main_model = ScriptedModel(label="main", script=[
    ai("", call("task", description="build", subagent_type="builder")),
    ai("", call("task", description="verify", subagent_type="verifier")),
    ai("all done"),
])

agent = create_deep_agent(
    model=main_model,
    backend=backend,
    subagents=[
        {"name": "builder", "description": "writes app code", "model": builder_model, "permissions": builder_perms},
        {"name": "verifier", "description": "writes checks", "model": verifier_model, "permissions": verifier_perms},
    ],
)
agent.invoke({"messages": [{"role": "user", "content": "go"}]})


def tool_results(model: ScriptedModel) -> list[str]:
    last = model.seen[-1]
    return [m.content for m in last if isinstance(m, ToolMessage)]


results = {}
b = tool_results(builder_model)
v = tool_results(verifier_model)
print("builder tool results:", [r[:80] for r in b])
print("verifier tool results:", [r[:80] for r in v])

results["builder writes /app"] = (dirs["app"] / "page.tsx").exists()
results["builder blocked writing /acceptance"] = "denied" in b[1].lower()
results["builder blocked reading /hidden"] = "denied" in b[2].lower()
results["verifier writes /acceptance"] = (dirs["acceptance"] / "a.spec.ts").read_text() == "real check"
results["verifier reads /hidden"] = "hidden variant" in v[1]
results["verifier blocked writing /app"] = (dirs["app"] / "page.tsx").read_text() == "export default 1" and "denied" in v[2].lower()
results["routes land in separate host dirs"] = sorted(p.name for p in root.rglob("*") if p.is_file()) == ["a.spec.ts", "h.spec.ts", "page.tsx"]

for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
