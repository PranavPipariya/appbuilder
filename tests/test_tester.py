import time
"""The spec-only tester and the clean test environment (no Docker, scripted models)."""

import json
from types import SimpleNamespace

from appbuilder.checks import VerificationRunner, extract_all_spec_check_ids, verify_hashes
from appbuilder.config import Settings
from appbuilder.ledger import Ledger
from appbuilder.testenv import BASE_URL, TestEnv
from appbuilder.tester import run_spec_tester, spec_source
from appbuilder.trace import Tracer
from appbuilder.verifier import spec_problem
from appbuilder.workspace import Project
from fake import ScriptedModel, ai, call


def _setup(tmp_path):
    p = Project.create("tester app", root=tmp_path)
    led = Ledger(p.harness / "intent")
    ids = []
    for title, statement in [("Add a book", "A signed-in user adds a book and it is still listed after reload"),
                             ("Private list", "Another user can't see my books"),
                             ("Email digest", "Users get a weekly email digest"),
                             ("Sort", "Books are sorted newest first")]:
        i = led.propose(title=title, statement=statement, source="stated", by="intent")
        led.set_status(i, "approved", by="user")
        ids.append(i)
    return p, led, ids


def _fake_runner(calls):
    import threading
    lock, seen = threading.Lock(), {"flaky": 0}

    def run(stack, body, *, env=None, helpers="", timeout=150):
        calls.append({"env": env, "helpers": helpers})  # the test issues checks one turn at a time
        if "getBoundingClientRect" in body:
            return {"status": 200, "items": [["button", "button", "", "Add book", ""]]}
        if "APP_BROKEN" in body:
            return {"__error": "EXPECTATION: book still listed after reload"}
        if "FLAKY" in body:
            with lock:
                seen["flaky"] += 1
                n = seen["flaky"]
            return {"__error": "timeout"} if n % 2 else {"ok": True}
        return {"ok": True}
    return run


def test_tester_freezes_only_what_reproduced_and_links_it(tmp_path):
    p, led, (add, private, email, sort) = _setup(tmp_path)
    calls = []
    model = ScriptedModel(script=[
        ai("", call("look", route="/", signed_in=True)),
        ai("", call("try_check", requirement_id=add, expectation="after adding a book and reloading, it is still listed",
                    body="// APP_BROKEN", variant_body="// a title with an apostrophe")),
        ai("", call("try_check", requirement_id=private, expectation="a second user can't open my book", body="// ok", negative=True)),
        ai("", call("try_check", requirement_id=sort, expectation="newest book is first", body="// FLAKY")),
        ai("", call("try_check", requirement_id="I-99", expectation="not mine", body="// ok")),
        ai("", call("TesterReport", results=[
            {"requirement_id": add, "probe_id": "T1"},
            {"requirement_id": private, "probe_id": "T2"},
            {"requirement_id": sort, "probe_id": "T3"},
            {"requirement_id": email, "cannot_test": "needs a real inbox"}])),
    ])
    stack = SimpleNamespace(project=p)
    env = {"APP_URL": BASE_URL, "DB_RO_URL": "postgres://ro@db/check_x"}
    from appbuilder.tester import FailureReview
    reviewed = []
    def reviewer(req, probe, snapshot):
        reviewed.append((req.id, probe.id, "page_when" not in snapshot))
        return FailureReview(fault="app", reason="the book is gone after reload")
    out = run_spec_tester(stack, led, [led.entries[i] for i in (add, private, email, sort)], env=env, settings=Settings(),
                          tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner(calls), reviewer=reviewer)
    assert [r[:2] for r in reviewed] == [(add, "T1")]                         # only the failing check is reviewed

    # every browser run went to the clean environment with the tester's own helpers
    assert calls and all(c["env"] == env and "async function signUp" in c["helpers"] for c in calls)
    # a failing-twice check is still a real check (the app is wrong); a flaky one is not frozen
    assert {(f["requirement_id"], f["outcome"]) for f in out.frozen} == {(add, "fail"), (private, "pass")}
    assert out.flaky == [sort] and out.untestable == {email: "needs a real inbox"}
    ids = extract_all_spec_check_ids(p.harness / "acceptance")
    assert set(ids) == {"UT-01", "UT-02"}
    assert led.entries[add].checks == ["UT-01"] and led.entries[private].negative == ["UT-02"]
    assert (p.harness / "hidden" / "ut-01-h1.spec.ts").exists()          # the variant ran twice too
    assert verify_hashes(p.harness).ok                                   # frozen: nobody can edit them unnoticed
    assert not any("I-99" in json.dumps(f) for f in out.frozen)          # can't attach checks to other entries


def test_frozen_spec_is_self_contained_and_passes_the_spec_rules():
    src = spec_source("UT-03", 'a second user can\'t see "my" list', "await signUp(page, 'owner');", "I-02 Private list: ...")
    assert '[UT-03] a second user can\'t see \'my\' list' in src           # quotes can't break the title
    assert 'import { Client as PgClient } from "pg"' in src and "async function signUp" in src
    assert "test.setTimeout(90_000)" in src and "require(" not in src
    assert spec_problem(src) is None                                     # no serial mode, no fixed accounts


def test_uncovered_skips_untestable_until_the_requirement_changes(tmp_path):
    p, led, (add, private, email, sort) = _setup(tmp_path)
    runner = VerificationRunner(SimpleNamespace(project=p), led)
    (p.harness / "acceptance").mkdir(exist_ok=True)
    (p.harness / "acceptance" / "spec").mkdir(exist_ok=True)
    (p.harness / "acceptance" / "spec" / "ut-01.spec.ts").write_text(spec_source("UT-01", "x", "", "x"))
    led.link_check(add, "UT-01", by="tester")
    from appbuilder.checks import _statement_key
    (p.harness / "acceptance" / "untestable.json").write_text(json.dumps({email: _statement_key(led.entries[email])}))
    assert {e.id for e in runner._uncovered()} == {private, sort}
    led.correct(email, "Users see a weekly digest page in the app", reason="no inbox")
    assert {e.id for e in runner._uncovered()} == {private, sort, email}  # reworded: worth testing again


def test_test_env_points_everything_at_the_fresh_database():
    env = TestEnv(SimpleNamespace(name="ab-x", project=None), db_name="check_abc")
    web = {"Config": {"Env": ["DATABASE_URL=postgres://app:app@db:5432/app", "BETTER_AUTH_SECRET=s", "NODE_ENV=development",
                              "S3_ENDPOINT=http://s3:8333"]}}
    e = env._env(web)
    assert e["DATABASE_URL"].endswith("/check_abc") and e["WORKFLOW_POSTGRES_URL"].endswith("/check_abc")
    assert e["BETTER_AUTH_URL"] == BASE_URL == e["TRUSTED_ORIGINS"] and "NODE_ENV" not in e
    assert e["S3_ENDPOINT"] == "http://s3:8333" and e["BETTER_AUTH_SECRET"] == "s"   # kits keep working
    assert e["AUTH_RATE_LIMIT"] == "off"   # many fresh sign-ups from one runner IP (F41)
    assert env.runner_env() == {"APP_URL": BASE_URL, "DB_RO_URL": "postgres://verifier_ro:verifier_ro@db:5432/check_abc"}
    assert env.container == "ab-x-checkweb"


def test_correcting_a_requirement_retires_its_tester_checks(tmp_path):
    from appbuilder.checks import record_hashes, retire_checks
    p, led, (add, *_rest) = _setup(tmp_path)
    (p.harness / "acceptance" / "spec").mkdir(parents=True, exist_ok=True)
    (p.harness / "hidden").mkdir(exist_ok=True)
    (p.harness / "acceptance" / "spec" / "ut-01.spec.ts").write_text(spec_source("UT-01", "old wording", "", "x"))
    (p.harness / "hidden" / "ut-01-h1.spec.ts").write_text(spec_source("UT-01-h1", "old wording", "", "x"))
    led.link_check(add, "UT-01", by="tester")
    record_hashes(p.harness)
    old = led.correct(add, "A signed-in user adds a book with a rating", reason="changed")
    assert retire_checks(p.harness, old) == ["ut-01.spec.ts", "ut-01-h1.spec.ts"]
    assert "UT-01" not in extract_all_spec_check_ids(p.harness / "acceptance") and verify_hashes(p.harness).ok


def test_open_api_sweep_lists_every_signed_out_mutation(tmp_path):
    from appbuilder.checks import api_mutations
    api = tmp_path / "src" / "app" / "api"
    (api / "bookmarks" / "[id]").mkdir(parents=True)
    (api / "auth" / "[...all]").mkdir(parents=True)
    (api / "bookmarks" / "route.ts").write_text("export async function GET() {}\nexport async function POST() {}\n")
    (api / "bookmarks" / "[id]" / "route.ts").write_text("export async function DELETE() {}\nexport const PATCH = async () => {};\n")
    (api / "auth" / "[...all]" / "route.ts").write_text("export const { GET, POST } = handler;\nexport async function POST() {}\n")
    calls = api_mutations(tmp_path)
    fake = "/api/bookmarks/00000000-0000-4000-8000-000000000000"
    assert sorted(calls) == sorted([("POST", "/api/bookmarks"), ("DELETE", fake), ("PATCH", fake)])   # no GETs, no auth routes


def test_fix_rounds_recheck_only_what_failed_first(tmp_path, monkeypatch):
    from appbuilder.checks import CheckResult, LayerResult, VerificationRunner
    import appbuilder.checks as checks_mod
    p, led, _ = _setup(tmp_path)
    r = VerificationRunner(SimpleNamespace(project=p), led)
    r._last_failed, r._last_ws = ["UT-02"], "old"
    r._last_checks = [CheckResult(id="UT-01", status="pass"), CheckResult(id="UT-02", status="fail")]
    monkeypatch.setattr(checks_mod, "git_workspace_hash", lambda app: "new")
    monkeypatch.setattr(r, "_run_in_web", lambda *a, **k: LayerResult(ok=True, summary="clean"))
    greps = []
    def still_failing(verify_dir, ev, grep=None):
        greps.append(grep)
        return [CheckResult(id="UT-02", status="fail", symptom="EXPECTATION: winner shown")], False
    monkeypatch.setattr(r, "_run_playwright_suite", still_failing)
    full = []
    monkeypatch.setattr(r, "_run_rest", lambda *a, **k: full.append(1))
    rep = r.run("run1")
    assert greps == [r"\[(UT\-02)\]"] and not full                         # only the failing check, no full run
    assert rep.quick and not rep.overall_ok and {c.id for c in rep.checks} == {"UT-01", "UT-02"}
    # once it passes, the full clean verification runs
    monkeypatch.setattr(r, "_run_playwright_suite", lambda verify_dir, ev, grep=None: ([CheckResult(id="UT-02", status="pass")], True))
    monkeypatch.setattr(checks_mod, "git_workspace_hash", lambda app: "newer")
    r.run("run2")
    assert full == [1]


def test_large_plans_are_split_for_parallel_testers():
    from appbuilder.tester import split_groups
    assert split_groups(list(range(4))) == [[0, 1, 2, 3]]                    # small plan: one tester
    g = split_groups(list(range(23)))
    assert len(g) == 4 and sum(g, []) == list(range(23)) and max(map(len, g)) <= 6
    assert len(split_groups(list(range(60)))) == 4                          # never more than 4 testers


def test_a_failing_check_that_is_the_checks_fault_is_not_frozen(tmp_path):
    from appbuilder.tester import FailureReview
    p, led, (add, *_rest) = _setup(tmp_path)
    model = ScriptedModel(script=[
        ai("", call("explore", steps="await page.goto('/')")),
        ai("", call("try_check", requirement_id=add, expectation="the book is listed after reload", body="// APP_BROKEN")),
        ai("", call("TesterReport", results=[{"requirement_id": add, "probe_id": "T1"}])),
    ])
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL}, settings=Settings(),
                          tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner([]),
                          reviewer=lambda req, probe, snap: FailureReview(fault="check", reason="looked for a 'Books' heading the page calls 'Library'"))
    assert out.frozen == [] and add in out.rejected and add in out.unreported   # written again next run, never locked in
    assert extract_all_spec_check_ids(p.harness / "acceptance") == {}


def test_tester_stops_at_its_time_limit_and_keeps_nothing_half_done(tmp_path):
    p, led, (add, *_rest) = _setup(tmp_path)
    calls = []
    model = ScriptedModel(script=[
        ai("", call("explore", steps="await page.goto('/')")),
        ai("", call("try_check", requirement_id=add, expectation="listed after reload", body="// ok")),
        ai("", call("TesterReport", results=[])),
    ])
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL}, settings=Settings(),
                          tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner(calls), time_limit_s=0)
    assert calls == [] and out.frozen == [] and out.unreported == [add]   # nothing ran after time's up; retried next run


def test_checks_survive_a_tester_that_never_hands_in_its_report(tmp_path):
    """F56: one group's missing report used to crash the step and throw away every group's checks."""
    p, led, (add, private, *_r) = _setup(tmp_path)
    model = ScriptedModel(script=[
        ai("", call("try_check", requirement_id=add, expectation="listed after reload", body="// ok")),
        ai("", call("try_check", requirement_id=private, expectation="other user sees nothing", body="// ok", negative=True)),
        ai("I ran out of time."),                                   # no TesterReport at all
    ])
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add], led.entries[private]], env={"APP_URL": BASE_URL},
                          settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner([]))
    assert {f["requirement_id"] for f in out.frozen} == {add, private}


def test_tester_past_its_deadline_is_stopped_and_keeps_its_checks(tmp_path):
    """F57: after "time's up" two groups kept calling tools until LangGraph's recursion limit."""
    p, led, (add, *_r) = _setup(tmp_path)
    check = lambda: ai("", call("try_check", requirement_id=add, expectation="listed after reload", body="// ok"))
    model = ScriptedModel(script=[check()] + [ai("", call("look", route="/")) for _ in range(300)])
    fake = _fake_runner([])
    slow = lambda *a, **k: (time.sleep(0.03), fake(*a, **k))[1]   # a real look takes seconds, not microseconds
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL},
                          settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model, runner=slow,
                          time_limit_s=0.4)
    assert {f["requirement_id"] for f in out.frozen} == {add}
    assert not [l for l in (p.harness / "runs").rglob("trace.jsonl") for x in l.read_text().splitlines() if "GraphRecursionError" in x]


def test_dead_test_browser_ends_the_tester_instead_of_looping(tmp_path):
    """F58: the runner hit its pids limit and every look returned an exec error; the tester retried 115 times."""
    p, led, (add, *_r) = _setup(tmp_path)
    model = ScriptedModel(script=[ai("", call("look", route="/habits")) for _ in range(300)])
    dead = lambda *a, **k: {"__error": "script failed (exit 128): OCI runtime exec failed: procReady not received"}
    calls = []
    run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL}, settings=Settings(),
                    tracer=Tracer(harness_dir=p.harness), model=model, runner=lambda *a, **k: (calls.append(1), dead())[1])
    assert len(calls) <= 4


def test_a_frozen_check_that_keeps_failing_is_reviewed_and_retired_when_wrong(tmp_path):
    """F67: checks that passed an email as the sign-up label could never pass, whatever the builder did."""
    from appbuilder.tester import FailureReview, recheck_stuck_checks
    p, led, (add, private, *_r) = _setup(tmp_path)
    spec = p.harness / "acceptance" / "spec"
    spec.mkdir(parents=True, exist_ok=True)
    for cid, req in (("UT-01", add), ("UT-02", private)):
        (spec / f"{cid.lower()}.spec.ts").write_text(f"test('{cid}', async () => {{ await signUp(page, 'a@b.test'); }});")
        led.link_check(req, cid)
    failing = [SimpleNamespace(id="UT-01", ledger_id=add, title="add", symptom="waitForURL timeout"),
               SimpleNamespace(id="UT-02", ledger_id=private, title="private", symptom="other user saw the book")]
    verdicts = {"UT-01": FailureReview(fault="check", reason="sign-up got an email as its label"),
                "UT-02": FailureReview(fault="app", reason="the other user's list shows the book")}
    retired = recheck_stuck_checks(p.harness, led, failing, p.harness / "runs", settings=Settings(),
                                   tracer=Tracer(harness_dir=p.harness), reviewer=lambda req, probe, snap: verdicts[probe.id])
    assert retired == ["UT-01"]
    assert not (spec / "ut-01.spec.ts").exists() and (spec / "ut-02.spec.ts").exists()
    assert "UT-01" not in led.entries[add].checks and "UT-02" in led.entries[private].checks


def test_old_signup_helper_in_frozen_checks_is_migrated(tmp_path):
    """F68: signUp(page, "Validation User") built an email with a space; sign-up rightly refused it forever."""
    from appbuilder.tester import OLD_EMAIL_LINE, NEW_EMAIL_LINE, migrate_helpers
    p, *_ = _setup(tmp_path)
    spec = p.harness / "acceptance" / "spec"
    spec.mkdir(parents=True, exist_ok=True)
    (spec / "ut-01.spec.ts").write_text(f"async function signUp(page, label) {{\n{OLD_EMAIL_LINE}\n}}")
    assert migrate_helpers(p.harness) == 1
    assert NEW_EMAIL_LINE in (spec / "ut-01.spec.ts").read_text() and migrate_helpers(p.harness) == 0


def test_accepted_unchecked_requirement_stops_counting_as_missing(tmp_path):
    """F69: a requirement the tester can't reach (a streak over several days) kept the gate failing forever."""
    from appbuilder.checks import accept_unchecked, load_accepted, _statement_key
    p, led, (add, *_r) = _setup(tmp_path)
    accept_unchecked(p.harness, led.entries[add])
    assert load_accepted(p.harness) == {add: _statement_key(led.entries[add])}


def test_debug_probe_is_refused_as_a_check(tmp_path):
    """F89: a try_check titled "debug" was frozen as a failing check."""
    p, led, (add, *_r) = _setup(tmp_path)
    model = ScriptedModel(script=[ai("", call("try_check", requirement_id=add, expectation="debug", body="// APP_BROKEN")),
                                  ai("", call("try_check", requirement_id=add, expectation="dump the page state", body="// APP_BROKEN")),
                                  ai("done")])
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL},
                          settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner([]))
    assert out.frozen == []


def test_tester_is_forced_to_write_checks_once_looking_is_spent():
    """F100: a cheap model looked at the same page ten times per slice and never wrote a check."""
    from types import SimpleNamespace
    from langchain_core.messages import ToolMessage
    from appbuilder.tester import ForceChecks

    class Req(SimpleNamespace):
        def override(self, **k):
            return Req(**{**self.__dict__, **k})
    tools = [SimpleNamespace(name=n) for n in ("look", "explore", "try_check", "TesterReport")]
    told = [ToolMessage(content="Look budget used up: write your checks now", tool_call_id="1")]
    attempted = set()
    f = ForceChecks({"I-01", "I-02"}, lambda: attempted, lambda: False)
    free = Req(messages=[], tools=tools, tool_choice=None)
    assert f._apply(free) is free                                     # still allowed to look around
    forced = f._apply(Req(messages=told, tools=tools, tool_choice=None))
    assert [t.name for t in forced.tools] == ["try_check"] and forced.tool_choice == "any"
    attempted.update({"I-01", "I-02"})
    assert f._apply(Req(messages=told, tools=tools, tool_choice=None)).tools == tools   # all tried: may report


def test_parallel_look_refusals_do_not_end_the_tester_before_it_checks(tmp_path):
    """F107: five looks in one call all hit the spent budget and the tester was ended before writing a check."""
    p, led, (add, *_r) = _setup(tmp_path)
    looks = ai("", *[call("look", route="/") for _ in range(12)])
    model = ScriptedModel(script=[looks, ai("", call("try_check", requirement_id=add, expectation="the book is listed after reload", body="// ok")),
                                  ai("done")])
    out = run_spec_tester(SimpleNamespace(project=p), led, [led.entries[add]], env={"APP_URL": BASE_URL},
                          settings=Settings(), tracer=Tracer(harness_dir=p.harness), model=model, runner=_fake_runner([]))
    assert [f["requirement_id"] for f in out.frozen] == [add]
