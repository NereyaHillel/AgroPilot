#!/usr/bin/env bash
# Run the real `npm audit --audit-level=critical` against a fixture advisory report.
# Usage (from services/frontend): npm_audit_with_fixture.sh FIXTURE.json
# Exits with npm audit's own exit code.
set -uo pipefail
FIXTURE="$1"
PORT=4873
HERE="$(cd "$(dirname "$0")" && pwd)"
CACHE="$(mktemp -d)"  # npm caches advisory answers; a shared cache would mix fixtures

python3 "$HERE/fake_npm_advisories.py" "$FIXTURE" "$PORT" &
SERVER=$!
trap 'kill "$SERVER"; rm -rf "$CACHE"' EXIT
for _ in $(seq 1 50); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break
  sleep 0.1
done

npm audit --audit-level=critical --registry "http://127.0.0.1:$PORT/" --cache "$CACHE" --fetch-retries=0
