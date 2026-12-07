"""Phase 10: repo import — compatibility, safe copy, behavior baseline, conventions."""
import asyncio
import json
import shutil

from appbuilder.config import TEMPLATE_DIR, Settings
from appbuilder.importer import baseline_specs, check_compatibility, create_imported_project, infer_conventions
from appbuilder.ledger import Ledger
from appbuilder.trace import Tracer
from fake import ScriptedModel, ai, call


def _repo(tmp_path, name, pkg, app_dir=True):
    r = tmp_path / name
    (r / ("src/app" if app_dir else "pages")).mkdir(parents=True)
    (r / "package.json").write_text(json.dumps(pkg))
    return r


def test_compatibility_levels(tmp_path):
    assert check_compatibility(TEMPLATE_DIR / "app").level == "supported"
    vite = _repo(tmp_path, "vite", {"dependencies": {"react": "19", "vite": "7"}})
    c = check_compatibility(vite)
    assert c.level == "unsupported" and "not a Next.js app" in c.reasons[0]
    pages = _repo(tmp_path, "pages", {"dependencies": {"next": "14.2.0"}}, app_dir=False)
    assert check_compatibility(pages).level == "unsupported"
    prisma = _repo(tmp_path, "prisma", {"dependencies": {"next": "16.1.0", "prisma": "6"}, "devDependencies": {"typescript": "5"}})
    (prisma / "package-lock.json").write_text("{}")
    c = check_compatibility(prisma)
    assert c.level == "partial" and c.package_manager == "npm" and "prisma migrate deploy" in c.migrate_command
    assert c.dev_command.startswith("npm install && npm exec prisma migrate deploy && npm exec next dev")


def test_import_copies_safely_and_keeps_original(tmp_path):
    src = tmp_path / "orig"
    shutil.copytree(TEMPLATE_DIR / "app", src)
    (src / "node_modules").mkdir(exist_ok=True); (src / "node_modules" / "x.js").write_text("x")
    (src / ".env").write_text("SECRET=1")
    (src / ".git").mkdir(); (src / ".git" / "HEAD").write_text("ref")
    proj, compat = create_imported_project(src, "Imported Notes", root=tmp_path / "projects")
    assert compat.level == "supported" and proj.slug == "imported-notes"
    assert not (proj.app / "node_modules").exists() and not (proj.app / ".env").exists()
    assert (proj.app / ".git").exists() and proj.git("log", "--format=%s") == "imported (unchanged)"
    assert (src / ".git" / "HEAD").read_text() == "ref"                 # the original repo is untouched
    assert "pnpm install" in proj.meta["web_command"] and proj.meta["imported_from"] == str(src)


def test_baseline_freezes_only_twice_passing_probes(tmp_path):
    proj, _ = create_imported_project(TEMPLATE_DIR / "app", "b", root=tmp_path)
    probes = [{"title": "notes page loads for a signed-in user", "body": "await signUp(page);", "runs": [{"ok": True, "__console_errors": []}] * 2},
              {"title": "flaky", "body": "x", "runs": [{"ok": True, "__console_errors": []}, {"__error": "timeout"}]},
              {"title": "fails", "body": "y", "runs": [{"__error": "e"}] * 2}]
    ids = baseline_specs(proj, probes)
    spec = (proj.harness / "acceptance" / "baseline" / "bl-01.spec.ts").read_text()
    assert ids == ["BL-01"] and "[BL-01] existing behavior: notes page loads" in spec and "async function signUp(page: any)" in spec
    assert json.loads((proj.harness / "acceptance" / "hashes.json").read_text())


def test_conventions_become_inferred_entries_and_memory(tmp_path):
    proj, _ = create_imported_project(TEMPLATE_DIR / "app", "c", root=tmp_path)
    led = Ledger(proj.harness / "intent")
    out = {"conventions": [{"title": "Owner from session", "statement": "Data functions take the owner id from the session, never from input", "category": "constraint"},
                           {"title": "Zod at the edge", "statement": "Inputs are validated with zod safeParse", "category": "constraint"}],
           "summary": "A private notes app with email sign-up."}
    m = ScriptedModel(script=[ai("", call("Conventions", **out))])
    asyncio.run(infer_conventions(proj, led, settings=Settings(), tracer=Tracer(harness_dir=proj.harness), model=m))
    assert [e.source for e in led.entries.values()] == ["inferred", "inferred"] and all(e.status == "proposed" for e in led.entries.values())
    assert "never from input" in (proj.harness / "memory" / "AGENTS.md").read_text()
    assert json.loads((proj.harness / "acceptance" / "contract.json").read_text())["goal"].startswith("A private notes app")
    sent = json.loads(m.seen[0][-1].content)
    assert "src/server/notes.ts" in sent["files"] and any(k.endswith("schema.ts") for k in sent["contents"])
