"""Phase 8 deploy flow with stand-in providers: gate, order, approval, idempotency, crash safety."""
import asyncio

import pytest

from appbuilder.checks import CheckResult, RunReport
from appbuilder.deploy.flow import DeployFlow, predeploy_gate
from appbuilder.deploy.journal import Journal, Uncertain
from appbuilder.deploy.targets import Env, Preflight, VercelTarget
from appbuilder.ledger import Ledger
from appbuilder.workspace import Project


class FakeTarget:
    name = "fly"

    def __init__(self):
        self.calls = []

    def preflight(self):
        return Preflight(ok=True, account="me")

    def provision(self, project):
        self.calls.append("provision"); return {"fly_app": project.slug}

    def deploy_preview(self, project, sha, url):
        self.calls.append(("preview", url)); return Env(kind="preview", url="https://p.example.test", app="app-pr")

    def deploy_production(self, project, sha, url):
        self.calls.append(("production", url)); return Env(kind="production", url="https://app.example.test", app="app")

    def teardown_preview(self, env):
        self.calls.append(("teardown", env.app))

    def attach_domain(self, env, domain):
        return ["CNAME www app.fly.dev"]


class FakeNeon:
    def __init__(self):
        self.calls = []

    def create_project(self, name):
        self.calls.append("project"); return {"project_id": "p1", "branch_id": "main", "uri": "postgres://u:prodsecret@main/db"}

    def create_branch(self, pid, name, parent=None):
        self.calls.append(("branch", name)); return {"branch_id": name, "uri": f"postgres://u:pw@{name}/db", "pooled_uri": "x"}

    def delete_branch(self, pid, bid):
        self.calls.append(("delete", bid))


def _project(tmp_path):
    p = Project.create("shop", root=tmp_path)
    return p, Ledger(p.harness / "intent")


def _report(p, ok=True, neg="pass"):
    return RunReport(run_id="r", git_sha=p.head(), workspace_hash="w", hashes_ok=True, static_ok=True, boot_ok=True,
                     regression_ok=ok, checks=[CheckResult(id="AC-01a", status="pass"), CheckResult(id="AC-01n", status=neg, kind="negative")])


def _flow(p, led, answers, target=None, neon=None, report=None, smoke_ok=True):
    said, asked = [], []
    it = iter(answers)

    async def ask(q):
        asked.append(q); return next(it)

    migrations, smokes = [], []
    flow = DeployFlow(p, stack=None, ledger=led, ask=ask, say=said.append, secrets={}, target=target or FakeTarget(), neon=neon or FakeNeon(),
                      smoke_fn=lambda stack, url: (smokes.append(url) or (smoke_ok, "3 pages ok")),
                      migrate_fn=lambda stack, url: migrations.append(url) or "ok", cleanup_fn=lambda url: None,
                      report_loader=lambda: report)
    return flow, said, asked, migrations, smokes


def test_gate_blocks_unverified_and_failing_security(tmp_path):
    p, led = _project(tmp_path)
    assert not predeploy_gate(p, None).ok
    assert any("security" in x for x in predeploy_gate(p, _report(p, neg="fail")).problems)
    (p.app / "src" / "keys.ts").write_text('export const k = "sk_live_' + "a" * 24 + '";\n'); p.commit_turn("oops")
    g = predeploy_gate(p, _report(p))
    assert any("secret scan" in x and "keys.ts" in x for x in g.problems)


def test_happy_path_order_and_idempotent_rerun(tmp_path):
    p, led = _project(tmp_path)
    t, n = FakeTarget(), FakeNeon()
    flow, said, asked, migrations, smokes = _flow(p, led, ["fly", "", "y"], target=t, neon=n, report=_report(p))
    out = asyncio.run(flow.run())
    assert out.ok and out.production.url == "https://app.example.test"
    assert [c if isinstance(c, str) else c[0] for c in t.calls] == ["provision", "preview", "production", "teardown"]
    assert smokes == ["https://p.example.test", "https://app.example.test"]
    assert ("delete", f"migrate-{p.head()[:7]}") in n.calls and ("delete", f"preview-{p.head()[:7]}") in n.calls  # nothing leaks
    assert "values never shown" in asked[-1] and "prodsecret" not in asked[-1]
    assert Journal(p.harness / "deploy" / "journal.jsonl").open_previews() == []
    # re-run at the same commit: the journal replays; nothing is provisioned or deployed twice
    t.calls.clear()
    flow2, *_ = _flow(p, led, ["y"], target=t, neon=n, report=_report(p))
    out2 = asyncio.run(flow2.run())
    assert out2.ok and t.calls == []


def test_declined_approval_tears_down_preview(tmp_path):
    p, led = _project(tmp_path)
    t = FakeTarget()
    flow, said, *_ = _flow(p, led, ["vercel", "", "n"], target=t, report=_report(p))
    out = asyncio.run(flow.run())
    assert not out.ok and out.stage == "approval" and ("teardown", "app-pr") in t.calls
    assert not any(c[0] == "production" for c in t.calls if isinstance(c, tuple))


def test_crash_mid_production_is_never_retried_blindly(tmp_path):
    p, led = _project(tmp_path)
    j = Journal(p.harness / "deploy" / "journal.jsonl")
    j._append(__import__("appbuilder.deploy.journal", fromlist=["JournalEntry"]).JournalEntry(
        key=f"prod:fly:{p.head()}", op="deploy_production", status="started", params={}))
    with pytest.raises(Uncertain):
        j.run(f"prod:fly:{p.head()}", "deploy_production", {}, lambda: "would deploy again")
    assert j.run(f"prod:fly:{p.head()}", "deploy_production", {}, lambda: "x", reconcile=lambda e: {"url": "found live"}) == {"url": "found live"}


def test_preflight_without_tokens_explains(tmp_path):
    assert VercelTarget({}).preflight().problems == ["no VERCEL_TOKEN in ~/.appbuilder/deploy.env"]
    p, led = _project(tmp_path)
    p.update_meta(deploy={"target": "vercel", "domain": None})
    flow = DeployFlow(p, None, led, ask=None, say=lambda m: None, secrets={}, report_loader=lambda: _report(p))
    out = asyncio.run(flow.run())
    assert out.stage == "preflight" and "VERCEL_TOKEN" in out.message and "NEON_API_KEY" in out.message
