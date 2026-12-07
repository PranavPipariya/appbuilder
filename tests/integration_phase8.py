"""Phase 8 parts that run locally: production image, one-off migrations, smoke test, user cleanup.
Run: uv run python tests/integration_phase8.py (no model calls, no provider accounts)."""
import shutil, subprocess, tempfile, time
from pathlib import Path
from appbuilder.config import TEMPLATE_DIR, clean_env
from appbuilder.workspace import Project
from appbuilder.stack import Stack, _run
from appbuilder.deploy.flow import predeploy_gate, run_migrations, smoke

root = Path(tempfile.mkdtemp(prefix="ab-p8-", dir=Path.home() / "appbuilder-projects"))
p = Project.create("p8", root=root); s = Stack(p); results = {}
tag = "appbuilder-prodcheck:local"
try:
    s.up()
    t0 = time.time()
    b = subprocess.run(["docker", "build", "-q", "-t", tag, "-f", str(TEMPLATE_DIR / "docker" / "prod.Dockerfile"), str(p.app)],
                       capture_output=True, text=True, env=clean_env(), timeout=1800)
    print(f"prod image: rc={b.returncode} in {time.time()-t0:.0f}s {b.stderr[-400:]}")
    results["production image builds (next build inside)"] = b.returncode == 0
    # a separate database for the 'production' run, migrated by the one-off container
    _run(["docker", "exec", s.container("db"), "psql", "-U", "app", "-d", "app", "-c", "CREATE DATABASE prod OWNER app"], check=False)
    prod_url = "postgres://app:app@db:5432/prod"
    print("migrate:", run_migrations(s, prod_url))
    tables = _run(["docker", "exec", s.container("db"), "psql", "-U", "app", "-d", "prod", "-tAc", "select count(*) from information_schema.tables where table_schema='public'"]).stdout.strip()
    results["one-off container migrates a fresh database"] = int(tables or 0) >= 5
    net = f"{s.name}_default"
    secret = p.secrets()["BETTER_AUTH_SECRET"]
    subprocess.run(["docker", "rm", "-f", "prodcheck"], capture_output=True)
    r = subprocess.run(["docker", "run", "-d", "--name", "prodcheck", "--network", net, "-e", "DATABASE_URL", "-e", "BETTER_AUTH_SECRET",
                        "-e", "BETTER_AUTH_URL=http://prodcheck:3000", tag], capture_output=True, text=True,
                       env={**clean_env(), "DATABASE_URL": prod_url, "BETTER_AUTH_SECRET": secret})
    for _ in range(60):
        up = _run(["docker", "exec", s.container("runner"), "node", "-e", 'fetch("http://prodcheck:3000/").then(r=>console.log(r.status)).catch(()=>console.log(0))'], check=False).stdout.strip()
        if up == "200":
            break
        time.sleep(2)
    results["production server (next start) serves pages"] = up == "200"
    ok, summary = smoke(s, "http://prodcheck:3000")
    print("smoke:", ok, summary)
    results["smoke test passes against the production build"] = ok
    users = lambda: _run(["docker", "exec", s.container("db"), "psql", "-U", "app", "-d", "prod", "-tAc",
                          "select count(*) from \"user\" where email like 'probe-%@example.test'"]).stdout.strip()
    before = users()
    # Same command remove_synthetic_users() runs against Neon, here on the project network (the local db
    # isn't reachable from a plain `docker run`).
    _run(["docker", "run", "--rm", "--network", net, "-e", "PGURL", "postgres:18-alpine", "sh", "-c",
          "psql \"$PGURL\" -c \"DELETE FROM \\\"user\\\" WHERE email LIKE 'probe-%@example.test'\""], env={**clean_env(), "PGURL": prod_url})
    print(f"synthetic users before={before} after={users()}")
    results["synthetic user created, then removed"] = before == "1" and users() == "0"
    results["pre-deploy secret scan is clean on the app"] = not [x for x in predeploy_gate(p, None).problems if "secret scan" in x]
finally:
    subprocess.run(["docker", "rm", "-f", "prodcheck"], capture_output=True)
    s.down(volumes=True); shutil.rmtree(root)
for k, v in results.items():
    print(("PASS" if v else "FAIL"), k)
raise SystemExit(0 if all(results.values()) else 1)
