"""Skill files: every one loads in deepagents' format, and the right ones reach the right role."""
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from deepagents.middleware.skills import _list_skills_with_errors

from appbuilder.skills import SKILLS_DIR, guidance, load_skills, select


def test_every_skill_loads_natively_and_has_all_sections():
    backend = CompositeBackend(default=StateBackend(), routes={"/skills/": FilesystemBackend(root_dir=SKILLS_DIR, virtual_mode=True)})
    meta, err = _list_skills_with_errors(backend, "/skills/")
    ours = load_skills()
    assert err is None and {m["name"] for m in meta} == {s.name for s in ours} and len(ours) >= 6
    assert all({"planning", "building", "testing"} <= set(s.sections) for s in ours)


def test_the_right_skills_reach_the_planner_and_tester():
    names = lambda text, role: {s.name for s in select(text, role)}
    game = "a multiplayer tic tac toe where I invite a friend with a link and we play live"
    assert {"realtime-multiplayer", "sharing-and-invites", "spec-writing", "stack-limits"} <= names(game, "planner")
    assert "spec-writing" not in names("a reading list where I track books", "tester")       # planner-only
    assert names("a reading list where I track books", "tester") == {"lists-and-records"}
    plan = guidance(game, "planner", "planning")
    assert "never a technology" in plan and "WebSocket" in plan and "### Skill: stack-limits" in plan
