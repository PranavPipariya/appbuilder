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


def test_retry_after_a_torn_down_preview_makes_fresh_ones(tmp_path):
    """F84: a retry at the same commit replayed the deleted branches and preview as "done"."""
    p, led = _project(tmp_path)
    t, n = FakeTarget(), FakeNeon()
    asyncio.run(_flow(p, led, ["vercel", "", "n"], target=t, neon=n, report=_report(p))[0].run())
    t.calls.clear()
    out = asyncio.run(_flow(p, led, ["y"], target=t, neon=n, report=_report(p))[0].run())
    assert out.ok and [c if isinstance(c, str) else c[0] for c in t.calls][:2] == ["preview", "production"]
    assert ("delete", f"preview-{p.head()[:7]}-2") in n.calls


def test_crash_mid_production_is_never_retried_blindly(tmp_path):
    p, led = _project(tmp_path)
    j = Journal(p.harness / "deploy" / "journal.jsonl")
    j._append(__import__("appbuilder.deploy.journal", fromlist=["JournalEntry"]).JournalEntry(
        key=f"prod:fly:{p.head()}", op="deploy_production", status="started", params={}))
    with pytest.raises(Uncertain):
        j.run(f"prod:fly:{p.head()}", "deploy_production", {}, lambda: "would deploy again")
    assert j.run(f"prod:fly:{p.head()}", "deploy_production", {}, lambda: "x", reconcile=lambda e: {"url": "found live"}) == {"url": "found live"}


def test_preflight_without_tokens_explains(tmp_path, monkeypatch):
    import appbuilder.deploy.targets as targets

    def not_logged_in(*a, **k):
        raise targets.DeployError("Error: No existing credentials found")
    monkeypatch.setattr(targets, "_cli", not_logged_in)  # no token and no `vercel login` session
    problems = VercelTarget({}).preflight().problems
    assert len(problems) == 1 and "VERCEL_TOKEN" in problems[0] and "vercel login" in problems[0]
    monkeypatch.setattr(targets, "_cli", lambda *a, **k: "Vercel CLI 46.0.0\nsomeone\n")
    assert VercelTarget({}).preflight().account == "someone"            # a CLI login is enough
    monkeypatch.setattr(targets, "_cli", not_logged_in)
    p, led = _project(tmp_path)
    p.update_meta(deploy={"target": "vercel", "domain": None})
    flow = DeployFlow(p, None, led, ask=None, say=lambda m: None, secrets={}, report_loader=lambda: _report(p))
    out = asyncio.run(flow.run())
    assert out.stage == "preflight" and "VERCEL_TOKEN" in out.message and "NEON_API_KEY" in out.message


def test_fixed_database_url_deploys_to_production_only_and_claims_the_db(tmp_path, monkeypatch):
    import appbuilder.deploy.flow as flow_mod
    monkeypatch.setattr(flow_mod, "HOME", tmp_path)                       # never touch the real ~/.appbuilder
    p, led = _project(tmp_path)
    t = FakeTarget()
    flow, said, asked, migrations, smokes = _flow(p, led, ["vercel", "", "y"], target=t, report=_report(p))
    flow._neon, flow.secrets = None, {"DATABASE_URL": "postgres://u:pw@ep-x.neon.tech/db"}
    out = asyncio.run(flow.run())
    assert out.ok and out.production.url == "https://app.example.test" and out.preview is None
    assert [c for c in t.calls if c != "provision"] == [("production", "postgres://u:pw@ep-x.neon.tech/db")]  # no preview
    assert migrations == ["postgres://u:pw@ep-x.neon.tech/db"] and smokes == ["https://app.example.test"]
    assert "no preview branch" in " ".join(said) and "preview: none" in asked[-1]
    assert (tmp_path / "deploy-db-owner").read_text() == "shop"
    # a second app can't take the same database
    p2 = Project.create("blog", root=tmp_path / "b")
    flow2, *_ = _flow(p2, Ledger(p2.harness / "intent"), ["vercel", ""], target=FakeTarget(), report=_report(p2))
    flow2._neon, flow2.secrets = None, {"DATABASE_URL": "postgres://u:pw@ep-x.neon.tech/db"}
    out2 = asyncio.run(flow2.run())
    assert not out2.ok and "already belongs to 'shop'" in out2.message


def test_pooled_url_is_not_pooled_twice():
    from appbuilder.deploy.targets import _pooled
    assert _pooled("postgres://u:p@ep-cool-1.us-east-2.aws.neon.tech/db") == "postgres://u:p@ep-cool-1-pooler.us-east-2.aws.neon.tech/db"
    assert _pooled("postgres://u:p@ep-cool-1-pooler.us-east-2.aws.neon.tech/db").count("-pooler") == 1


def test_vercel_production_link_is_the_public_domain_and_corepack_is_on(monkeypatch):
    import appbuilder.deploy.targets as targets
    calls = []

    def fake_cli(args, *, env, input=None, timeout=900, cwd=None):
        calls.append((args, input))
        if args[:2] == ["vercel", "deploy"]:
            return "Production: https://habits-k3j2h1-pranav.vercel.app [12s]\n"
        if args[:2] == ["vercel", "inspect"]:
            return ("Aliases\n  ╶ https://habits-pranav.vercel.app\n  ╶ https://habits.vercel.app\n"
                    "  ╶ https://habits-k3j2h1-pranav.vercel.app\n")
        if args[:3] == ["vercel", "env", "ls"]:
            added = [a[3] for a, _ in calls if a[:3] == ["vercel", "env", "add"]]
            return "\n".join(f" {n}  Hidden  Secret  Production  1s ago" for n in added)
        return ""
    monkeypatch.setattr(targets, "_cli", fake_cli)
    monkeypatch.setattr(targets, "is_public", lambda u: u == "https://habits.vercel.app")
    monkeypatch.setattr(targets.subprocess, "run", lambda *a, **k: None)
    project = type("P", (), {"app": "/tmp/x", "slug": "habits", "secrets": lambda self: {"BETTER_AUTH_SECRET": "s"}})()
    url = targets.VercelTarget({})._deploy(project, "postgres://u:p@ep-x.neon.tech/db", prod=True)
    assert url == "https://habits.vercel.app"                                  # public, not the login-protected one
    assert (["vercel", "env", "add", "ENABLE_EXPERIMENTAL_COREPACK", "--environment", "production", "--yes", "--force",
             "--sensitive"], "1") in calls


def test_env_that_vercel_silently_dropped_stops_the_deploy(monkeypatch):
    """F82: without a terminal, CLI 68 stopped at "Git branch?" and exited 0 having added nothing."""
    import pytest
    import appbuilder.deploy.targets as targets
    monkeypatch.setattr(targets, "_cli", lambda args, **k: "")          # env ls shows nothing
    monkeypatch.setattr(targets.subprocess, "run", lambda *a, **k: None)
    project = type("P", (), {"app": "/tmp/x", "slug": "s", "secrets": lambda self: {}})()
    with pytest.raises(targets.DeployError, match="DATABASE_URL"):
        targets.VercelTarget({})._deploy(project, "postgres://u:p@ep-x.neon.tech/db", prod=False)


def test_gate_accepts_spec_tester_checks_on_privacy_requirements(tmp_path):
    """F70: the tester links its privacy check as an ordinary check; the gate wanted contract-style negatives."""
    p, led = _project(tmp_path)
    i = led.propose(title="Private data", statement="Users only see their own habits", source="stated", by="intent", category="privacy")
    r = _report(p)
    r.checks = [CheckResult(id="UT-01", status="pass", ledger_id=i)]
    assert predeploy_gate(p, r).ok
    r.checks = [CheckResult(id="UT-01", status="pass", ledger_id=None)]
    g = predeploy_gate(p, r)
    assert g.ok and any("privacy" in x for x in g.warnings)   # F80: unproven privacy is a warning, not a stop


def test_unfinished_app_can_deploy_after_a_warning_but_a_broken_build_cannot(tmp_path):
    """F80: like Lovable, publish an unfinished app on purpose; never a broken build."""
    p, led = _project(tmp_path)
    r = _report(p, ok=False)
    r.missing_ledger_checks = ["I-02", "I-03"]
    g = predeploy_gate(p, r)
    assert g.ok and any("not tested" in w for w in g.warnings)
    r.static_ok = False
    assert not predeploy_gate(p, r).ok


def test_gate_refuses_an_unfinished_build_and_ignores_retired_checks(tmp_path):
    """F88: an interrupted build left 20 uncommitted files; a check retired after the report still blocked."""
    p, led = _project(tmp_path)
    r = _report(p)
    r.checks = [CheckResult(id="UT-03", status="fail", kind="negative")]   # retired: no spec file any more
    g = predeploy_gate(p, r)
    assert not any("negative authorization check is failing" in x for x in g.problems)
    (p.app / "src" / "half.ts").write_text("export {}\n")
    assert any("didn't finish" in x for x in predeploy_gate(p, r).problems)


def test_interrupted_build_that_matches_what_was_verified_is_saved_not_refused(tmp_path):
    """F92: Esc left 20 uncommitted files that were exactly what passed the clean build."""
    from appbuilder.guards import git_workspace_hash
    p, led = _project(tmp_path)
    (p.app / "src" / "done.ts").write_text("export const x = 1\n")
    r = _report(p)
    r.workspace_hash = git_workspace_hash(p.app)
    g = predeploy_gate(p, r)
    assert g.ok and g.save_first and "interrupted" in g.warnings[0]


def test_preview_is_asked_for_by_name_and_a_production_surprise_stops(monkeypatch):
    """F93: CLI 68 made a production deployment of a new project's first plain `vercel deploy`."""
    import json as _j
    import pytest
    import appbuilder.deploy.targets as targets
    calls = []

    def fake_cli(args, **k):
        calls.append(args)
        if args[:2] == ["vercel", "deploy"]:
            return "Vercel CLI 68\n" + _j.dumps({"status": "ok", "deployment": {"url": "https://a-abcdefghi-t.vercel.app",
                                                                             "readyState": "READY", "target": "production"}})
        if args[:3] == ["vercel", "env", "ls"]:
            return "\n".join(f" {a[3]}  Hidden  Secret  Preview  1s" for a in calls if a[:3] == ["vercel", "env", "add"])
        return ""
    monkeypatch.setattr(targets, "_cli", fake_cli)
    project = type("P", (), {"app": "/tmp/x", "slug": "s", "secrets": lambda self: {}})()
    with pytest.raises(targets.DeployError, match="production deployment when preview"):
        targets.VercelTarget({})._deploy(project, "postgres://u:p@ep-x.neon.tech/db", prod=False)
    assert ["vercel", "deploy", "--yes", "--environment", "preview", "--json"] in calls


def test_same_files_under_a_new_commit_still_count_as_verified(tmp_path):
    """F94: after the gate saved an interrupted build as a commit, the next /deploy refused on the commit id."""
    from appbuilder.guards import git_workspace_hash
    p, led = _project(tmp_path)
    r = _report(p)
    (p.app / "src" / "done.ts").write_text("export const x = 1\n")
    r.workspace_hash = git_workspace_hash(p.app)
    p.commit_turn("saved")
    assert predeploy_gate(p, r).ok


def test_first_vercel_deploy_skips_the_preview_and_goes_to_production_on_approval(tmp_path):
    """F105: Vercel refuses a preview as a project's first deployment."""
    from appbuilder.deploy.targets import DeployError
    p, led = _project(tmp_path)
    t, n = FakeTarget(), FakeNeon()

    def no_preview(*a, **k):
        raise DeployError("Can't create a Preview deployment. This project has no deployments yet, and a project's first deployment is assigned to Production.")
    t.deploy_preview = no_preview
    flow, said, asked, *_ = _flow(p, led, ["vercel", "", "y"], target=t, neon=n, report=_report(p))
    out = asyncio.run(flow.run())
    assert out.ok and out.production is not None and "first deploy" in " ".join(said)
    assert "preview: none" in asked[-1]
    assert ("delete", f"preview-{p.head()[:7]}") in n.calls        # its database branch isn't left behind


def test_smoke_handles_post_only_routes_and_catches_open_api(tmp_path, monkeypatch):
    """POST-only mutation endpoints (like /api/items/clear-checked) return 405 on GET and 401 on POST."""
    import json as _j
    from appbuilder.deploy import flow as df
    from appbuilder import runnerjs, supervise

    assert "resp.status() === 405" in df.SMOKE_JS and "page.request.post" in df.SMOKE_JS
    p, _ = _project(tmp_path)
    stack = type("S", (), {"project": p})()
    monkeypatch.setattr(supervise, "discover_routes", lambda app: (["/", "/api/items", "/api/items/clear-checked"], []))

    monkeypatch.setattr(runnerjs, "run_node", lambda s, script, timeout=300: (
        0, "__RESULT__" + _j.dumps({"routes": [["/", 200]], "api": [["/api/items", 401], ["/api/items/clear-checked", 401]], "signup": None})
    ))
    ok, summary = df.smoke(stack, "https://example.vercel.app")
    assert ok, summary

    monkeypatch.setattr(runnerjs, "run_node", lambda s, script, timeout=300: (
        0, "__RESULT__" + _j.dumps({"routes": [["/", 200]], "api": [["/api/items/clear-checked", 200]], "signup": None})
    ))
    ok2, summary2 = df.smoke(stack, "https://example.vercel.app")
    assert not ok2 and "401/403" in summary2


def test_neon_create_branch_prunes_stale_throwaways_on_422():
    from appbuilder.deploy.targets import DeployError, Neon
    n = Neon("k")
    deleted = []
    calls = {"post": 0}

    def fake_req(method, path, body=None):
        if method == "POST" and path.endswith("/branches"):
            calls["post"] += 1
            if calls["post"] == 1:
                raise DeployError("Neon API 422: branches limit exceeded")
            return {"branch": {"id": "br-new"}, "connection_uris": [{"connection_uri": "postgres://u:p@ep-x.neon.tech/db"}]}
        if method == "GET" and path.endswith("/branches"):
            return {"branches": [
                {"id": "br-main", "name": "production", "primary": True},
                {"id": "br-app", "name": "app-tomatoes", "primary": False},
                {"id": "br-old", "name": "preview-abc1234", "primary": False},
                {"id": "br-smk", "name": "app-smoke-01", "primary": False},
            ]}
        if method == "DELETE":
            deleted.append(path.split("/")[-1])
            return {}
        raise AssertionError((method, path))

    n._req = fake_req  # type: ignore[method-assign]
    out = n.create_branch("proj-1", "migrate-1234567")
    assert out["branch_id"] == "br-new" and calls["post"] == 2
    assert set(deleted) == {"br-old", "br-smk"}   # never touches production or app-tomatoes
