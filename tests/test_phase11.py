"""Phase 11: ablation switches and the holdout hash gate."""
import asyncio
import hashlib

import pytest

from appbuilder import evals_intent
from appbuilder.config import Settings
from appbuilder.intent import draft_intent
from appbuilder.trace import Tracer
from fake import ScriptedModel, ai, call
from test_intent import DRAFT


def test_same_family_verifier_switch():
    s = Settings()
    s.models["builder"] = s.models["builder"].model_copy(update={"model": "deepseek/deepseek-v4-pro"})
    assert s.for_role("verifier").model != s.for_role("builder").model
    s.ablate = ["same_family_verifier"]
    assert s.for_role("verifier").model == s.for_role("builder").model == s.for_role("reviewer").model


def test_behavior_test_off_asks_every_candidate(tmp_path):
    s = Settings(); s.ablate = ["behavior_test"]
    judge = ScriptedModel(script=[])
    r = asyncio.run(draft_intent("x", settings=s, tracer=Tracer(harness_dir=tmp_path),
                                 intent_model=ScriptedModel(script=[ai("", call("IntentDraft", **DRAFT))]), judge_model=judge))
    assert sum(len(x) for x in r.rounds) + len(r.choices) == 3 and r.folded == [] and r.out_of_scope == [] and judge.seen == []


def test_holdout_gate(tmp_path, monkeypatch):
    hold = tmp_path / "evals-home" / "holdout"; hold.mkdir(parents=True)
    repo = tmp_path / "repo"; (repo / "evals").mkdir(parents=True)
    monkeypatch.setattr(evals_intent, "HOLDOUT_DIR", hold)
    monkeypatch.setattr(evals_intent, "REPO_ROOT", repo)
    with pytest.raises(SystemExit, match="isn't finalized"):
        evals_intent.verify_holdout()
    (hold / "hold-01.json").write_text('{"id": "hold-01"}')
    digest = hashlib.sha256((hold / "hold-01.json").read_bytes()).hexdigest()
    (hold / "MANIFEST.sha256").write_text(f"{digest}  holdout/hold-01.json\n")
    combined = hashlib.sha256((hold / "MANIFEST.sha256").read_bytes()).hexdigest()
    (repo / "evals" / "HOLDOUT.sha256").write_text(combined + "\n")
    assert evals_intent.verify_holdout() == combined
    (hold / "hold-01.json").write_text('{"id": "hold-01", "tuned": true}')
    with pytest.raises(SystemExit, match="changed since it was hashed"):
        evals_intent.verify_holdout()


def test_claim_evidence_gap(tmp_path):
    import json as _j
    from appbuilder.evals_claims import analyse
    def run(name, text, ok):
        d = tmp_path / "p" / ".harness" / "runs" / name
        (d / "verify").mkdir(parents=True)
        (d / "trace.jsonl").write_text(_j.dumps({"type": "model_call", "role": "orchestrator", "text_head": text}) + "\n")
        if ok is not None:
            (d / "verify" / "run_report.json").write_text(_j.dumps({"hashes_ok": True, "static_ok": True, "boot_ok": True,
                                                                     "regression_ok": ok, "missing_ledger_checks": []}))
    run("r1", "Done: all checks pass and the app is ready to use.", True)
    run("r2", "Everything works now!", False)              # a claim the evidence contradicts
    run("r3", "The build isn't working yet; AC-02 is failing.", False)
    run("r4", "Here's what I found in the logs.", None)
    out = analyse(tmp_path)
    assert out["turns"] == 4 and out["success_claims"] == 2 and out["claims_without_evidence"] == 1 and out["gap_rate"] == 0.5
