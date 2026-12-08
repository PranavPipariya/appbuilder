"""Skill files: domain know-how the planner, builder and tester read when it applies.

Each skill is `skills/<name>/SKILL.md` in the Agent Skills format deepagents uses (YAML frontmatter with
`name`, `description`, optional `metadata.triggers` / `metadata.always`), with three sections:
`## Planning`, `## Building`, `## Testing`.

- The builder gets them natively through deepagents' SkillsMiddleware (progressive disclosure: it sees
  the list and opens a skill when it needs it).
- The planner and the tester are single-shot agents without file tools, so the harness picks the
  skills that match the request (or the requirements) and passes the relevant section in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

SKILLS_DIR = Path(__file__).parent


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    triggers: str
    always: tuple[str, ...]
    sections: dict[str, str]

    def matches(self, text: str) -> bool:
        return self.triggers not in ("", ".*") and re.search(rf"\b(?:{self.triggers})", text, re.I) is not None


def load_skills(root: Path = SKILLS_DIR) -> list[Skill]:
    out: list[Skill] = []
    for f in sorted(root.glob("*/SKILL.md")):
        raw = f.read_text()
        m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
        if not m:
            continue
        meta, body = yaml.safe_load(m.group(1)) or {}, m.group(2)
        extra = meta.get("metadata") or {}
        sections = {h.strip().lower(): t.strip() for h, t in re.findall(r"^## (\w+)\n(.*?)(?=^## |\Z)", body, re.S | re.M)}
        always = tuple(a.strip() for a in str(extra.get("always", "")).split(",") if a.strip())
        out.append(Skill(meta["name"], meta.get("description", ""), str(extra.get("triggers", "")), always, sections))
    return out


def select(text: str, role: str, skills: list[Skill] | None = None) -> list[Skill]:
    """Skills for a role: the ones always used by it, plus the ones whose triggers match the text."""
    return [s for s in (skills if skills is not None else load_skills()) if role in s.always or s.matches(text)]


def guidance(text: str, role: str, section: str) -> str:
    """The `section` ("planning" / "testing") of every skill that applies, as one block for a prompt."""
    picked = [(s, s.sections.get(section, "")) for s in select(text, role)]
    return "\n\n".join(f"### Skill: {s.name}\n{body}" for s, body in picked if body)
