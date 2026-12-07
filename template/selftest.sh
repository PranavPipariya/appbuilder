#!/usr/bin/env bash
# Build the template images, run the template in a throwaway project, run its self-test,
# then tear everything down. Usage: template/selftest.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
name="template-selftest"
proj="$HOME/appbuilder-projects/$name"

docker build -q -t appbuilder-app:dev -f "$here/docker/app.Dockerfile" "$here/app" >/dev/null
docker build -q -t appbuilder-runner:dev -f "$here/docker/runner.Dockerfile" "$here/docker" >/dev/null

mkdir -p "$proj"
rsync -a --delete --exclude node_modules --exclude .next "$here/app/" "$proj/app/"
cp "$here/compose.yaml" "$proj/compose.yaml"
cd "$proj"
export PROJECT="$name" BETTER_AUTH_SECRET="$(openssl rand -hex 32)"
[ "${KEEP:-0}" = 1 ] || trap 'docker compose down -v >/dev/null 2>&1 || true' EXIT

docker compose up -d >/dev/null 2>&1
for _ in $(seq 1 90); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$name-web-1")" = healthy ] && break
  sleep 2
done

runner="$name-runner-1"
docker exec "$runner" mkdir -p /runner/checks
docker cp "$here/checks/." "$runner:/runner/checks/" >/dev/null
# Boot layer stand-in: warm every route so first-hit compilation doesn't race the checks.
docker exec "$runner" node -e '
const routes = ["/", "/sign-in", "/sign-up", "/notes", "/api/notes"];
(async () => { for (const r of routes) { const res = await fetch(process.env.APP_URL + r, { redirect: "manual" }); console.log("warm", r, res.status); } })();'
docker exec -w /runner "$runner" npx playwright test --workers=2
