"""Harness configuration: where things live, settings, and the OpenRouter key.

The key is read into this process only. It is never written to os.environ, so no
child process (docker, git, node) can inherit it. Subprocesses get a scrubbed env
from `clean_env()`.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, Field

HOME = Path(os.environ.get("APPBUILDER_HOME", Path.home() / ".appbuilder"))
PROJECTS_ROOT = Path(os.environ.get("APPBUILDER_PROJECTS", Path.home() / "appbuilder-projects"))
REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_DIR = REPO_ROOT / "template"

Role = Literal["orchestrator", "intent", "builder", "verifier", "tester", "explorer", "reviewer", "judge"]
ROLES: tuple[Role, ...] = ("orchestrator", "intent", "builder", "verifier", "tester", "explorer", "reviewer", "judge")


class ModelSettings(BaseModel):
    model: str
    fallback: str | None = None
    temperature: float = 0.0
    max_tokens: int = 8000
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    show_reasoning: bool = False  # stream the reasoning text (the planner shows it live; no extra cost)
    # A stuck provider call used to hang a build for ~4 min (F65). Past this the call fails over to `fallback`.
    timeout_s: int = 150   # enforced by the harness per attempt (CallTimeout, F98); the builder gets longer


def _default_models() -> dict[str, ModelSettings]:
    # Cheap to make, strong to check (9 Dec 2026, with more credit): the builder side stays on
    # DeepSeek V4 Flash; everything that judges the work (spec tester, verifier, reviewer, explorer, and
    # the behavior test that decides which questions to ask) runs on Opus 5, a different family from
    # the builder, with Sonnet 5 as fallback. Not the 5.5 generation: Opus/Sonnet 5.5 and Fable 5.2 reject
    # forced tool calls, which our structured answers rely on (F44). Was Haiku 5.5 (7 Dec, low-credit lock).
    # Reliability first (9 Dec 2026, user): the orchestrator and builder run on DeepSeek V4 Pro (Flash had to be
    # boosted to Pro in most real runs anyway); planning stays on Flash, where it already works well.
    flash = ModelSettings(model="deepseek/deepseek-v4-flash", fallback="deepseek/deepseek-v4.1-flash")
    # Then (same day, user: "use a more reliable, expensive one"): the builder and coordinator move to Sonnet 5,
    # boosting to Opus 5. DeepSeek V4 Pro had 4-5 minute calls and stopped mid-thought without editing (F65, F66).
    # And then (user: "use a better building model, I don't mind"): Opus 5 builds, Sonnet 5 as fallback.
    # Spend less, keep it checked (user, 9 Dec evening): Sonnet 5 builds and boosts to Opus 5 after two failed
    # verifications; the chat model is Flash (it only answers questions now that the harness runs the loop);
    # the explorer and the decision report move to Sonnet. Every call that decides a verdict stays on Opus 5.
    builder_side = ModelSettings(model="anthropic/claude-sonnet-5", fallback="anthropic/claude-opus-5")
    sonnet = ModelSettings(model="anthropic/claude-sonnet-5", fallback="anthropic/claude-opus-5")
    checker_side = ModelSettings(model="anthropic/claude-opus-5", fallback="anthropic/claude-sonnet-5")
    return {
        "orchestrator": flash,
        "intent": flash.model_copy(update={"show_reasoning": True, "max_tokens": 16000}),  # reasoning alone hit 6.7k of 8k
        "builder": builder_side.model_copy(update={"max_tokens": 16000, "timeout_s": 240}),
        "verifier": checker_side,
        # Writing checks is high-volume back-and-forth: Sonnet 5 (strong, ~2x faster, 40% of Opus's price). Every
        # judgment that decides something (failure review before freezing, verdict, plan check) stays on Opus 5.
        "tester": ModelSettings(model="anthropic/claude-sonnet-5", fallback="anthropic/claude-opus-5"),
        "explorer": sonnet,
        "reviewer": sonnet,
        "judge": ModelSettings(model="google/gemini-3.6-flash", fallback="anthropic/claude-haiku-5.5", max_tokens=2000),
    }


class Settings(BaseModel):
    models: dict[str, ModelSettings] = Field(default_factory=_default_models)
    budget_cap_usd: float = 8.0   # per build; checking on Opus costs more than building
    question_timeout_s: int | None = 60  # None = off; Plan mode never times out
    playwright_workers: int = 1  # sequential by default: avoids cross-test DB races on shared-state apps (F108)
    ask_before_commands: bool = False  # True = pause for approval on commands outside the allow-list
    # How requirements get their checks. "spec_tester": after the build, a tester that sees only the
    # approved spec checks the app in a clean test environment and freezes what reproduces.
    # "contract": the original path, checks written before code from the frozen UI contract.
    check_mode: Literal["spec_tester", "contract"] = "spec_tester"
    # The builder starts cheap; after repeated failed verifications (or a stuck stop) it switches to this.
    builder_boost_model: str | None = "anthropic/claude-opus-5"
    # Never automatic (F90): two verifications failed because of the harness's own sign-up helper, the builder
    # switched itself to Opus and spent $2.58 "fixing" a working app. Opus only when the user answers `k`.
    boost_after_failed_verifications: int = 999
    # "slices": build as you go, each slice checked on the dev server, light final pass (F95).
    # "classic": build everything, then the full verification loop (the pre-redesign behaviour).
    build_mode: Literal["slices", "classic"] = "slices"
    builder_backend: Literal["deepagents", "codex"] = "deepagents"
    codex_model: str = "gpt-6.2-sol"
    test_env: bool = True
    llm_verifier: bool = False  # True: the verdict comes from an LLM reading the report (old path); default: from the report  # verify a production build on a fresh database, not the dev server
    explore_after_build: bool = False  # off by default since F95 (time and cost); /explore runs it. Was: light exploring pass + advisory judge after a verified plan build
    # Phase 11 ablations: turn a component off once to measure what it contributes (brief §9).
    # behavior_test, same_family_judge, ledger_injection, hidden_variants, explorer, decision_report, same_family_verifier
    ablate: list[str] = Field(default_factory=list)

    def off(self, component: str) -> bool:
        return component in self.ablate
    model_call_limit_per_run: int = 400
    tool_call_limit_per_run: int = 1500

    @classmethod
    def load(cls) -> "Settings":
        path = HOME / "settings.json"
        s = cls.model_validate_json(path.read_text()) if path.exists() else cls()
        if os.environ.get("APPBUILDER_CHEAP"):
            # Plumbing runs (`appbuilder smoke`): every role on the cheapest model. Tests the wiring (containers,
            # loop, deploy commands), not build quality: a run costs cents (F96).
            flash = ModelSettings(model="deepseek/deepseek-v4-flash", fallback="deepseek/deepseek-v4.1-flash", max_tokens=16000)
            s.models = {r: flash for r in _default_models()}
            s.builder_boost_model, s.budget_cap_usd, s.explore_after_build = None, 1.0, False
        if os.environ.get("APPBUILDER_BUILDER_BACKEND") in ("deepagents", "codex"):
            s.builder_backend = os.environ["APPBUILDER_BUILDER_BACKEND"]  # type: ignore[assignment]
        if os.environ.get("APPBUILDER_CODEX_MODEL"):
            s.codex_model = os.environ["APPBUILDER_CODEX_MODEL"]
        return s

    def save(self) -> None:
        HOME.mkdir(parents=True, exist_ok=True)
        (HOME / "settings.json").write_text(self.model_dump_json(indent=2))

    def for_role(self, role: str) -> ModelSettings:
        ms = self.models.get(role) or _default_models()[role]
        if self.off("same_family_verifier") and role in ("verifier", "explorer", "reviewer"):
            return self.for_role("builder")
        return ms


class Profile(BaseModel):
    kind: Literal["developer", "product", "custom"]
    note: str = ""

    @classmethod
    def load(cls) -> "Profile | None":
        path = HOME / "profile.json"
        return cls.model_validate_json(path.read_text()) if path.exists() else None

    def save(self) -> None:
        HOME.mkdir(parents=True, exist_ok=True)
        (HOME / "profile.json").write_text(self.model_dump_json(indent=2))


class MissingKey(RuntimeError):
    pass


def _env_candidates() -> list[Path]:
    out: list[Path] = []
    if os.environ.get("APPBUILDER_ENV_FILE"):
        out.append(Path(os.environ["APPBUILDER_ENV_FILE"]))
    out.append(HOME / ".env")
    # The main checkout of this repo (works from a git worktree too).
    try:
        common = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, check=True, env=clean_env(),
        ).stdout.strip()
        out.append(Path(common).parent / ".env")
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    out.append(REPO_ROOT / ".env")
    return out


def load_openrouter_key() -> str:
    """The OpenRouter key, from the process env or an env file. Never exported."""
    if os.environ.get("OPENROUTER_API_KEY"):
        return os.environ["OPENROUTER_API_KEY"]
    for path in _env_candidates():
        if path.is_file():
            value = dotenv_values(path).get("OPENROUTER_API_KEY")
            if value:
                return value
    raise MissingKey("OPENROUTER_API_KEY not found. Put it in ~/.appbuilder/.env or the repo's .env.")


_SAFE_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "SSH_AUTH_SOCK")


def clean_env(**extra: str) -> dict[str, str]:
    """A minimal environment for subprocesses. Never contains harness secrets."""
    env = {k: os.environ[k] for k in _SAFE_ENV if k in os.environ}
    env.update(extra)
    return env


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(path)
