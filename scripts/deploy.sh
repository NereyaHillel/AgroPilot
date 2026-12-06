#!/usr/bin/env bash
# Deploy the whole stack on the EC2 instance at the commit already checked out here.
# Run by .github/workflows/deploy.yaml after `git reset --hard <sha>`. Works on a fresh
# Ubuntu instance (installs Docker, uv and Node) and on one deployed many times before.
#
# Needs: POSTGRES_PASSWORD, AWS_S3_BUCKET, AWS_REGION. S3 access comes from the
# instance role; no AWS keys are written anywhere.
#
#   frontend          :3000  0.0.0.0 (the port open in the security group)
#   agent-service     :8003  127.0.0.1 (Bedrock access from the instance role)
#   planner-service   :8002  127.0.0.1
#   weather-service   :8001  127.0.0.1
#   registry-service  :8000  127.0.0.1
#   postgres          :5432  127.0.0.1, in Docker

set -euo pipefail

: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}"
: "${AWS_S3_BUCKET:?AWS_S3_BUCKET is not set}"
: "${AWS_REGION:?AWS_REGION is not set}"
# It goes into DATABASE_URL, so keep it URL-safe.
if ! [[ "$POSTGRES_PASSWORD" =~ ^[A-Za-z0-9]+$ ]]; then
  echo "POSTGRES_PASSWORD must contain only letters and digits" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICES="$REPO_DIR/services"
UV=/home/ubuntu/.local/bin/uv
NODE_VERSION=22.23.4
NODE_DIR="/opt/node-v$NODE_VERSION-linux-x64"
PG_CONTAINER=agropilot-postgres
PG_USER=agropilot
PG_DB=registry

step() { echo; echo "==> $*"; }

# Poll until the URL answers, or fail the deploy with the unit's last log lines.
# `systemctl restart` returns before the process is up, and a crash on startup must be a red deploy.
wait_healthy() {
  local unit="$1" url="$2" seconds="${3:-60}"
  for _ in $(seq 1 "$seconds"); do
    if curl -fsS -o /dev/null "$url"; then
      echo "$unit is healthy ($url)"
      return 0
    fi
    sleep 1
  done
  echo "$unit failed its health check ($url)" >&2
  sudo journalctl -u "$unit" -n 50 --no-pager >&2
  exit 1
}

# Write stdin to an env file, from scratch, readable only by ubuntu.
write_env() {
  rm -f "$1"  # an existing file would keep its old permissions
  (umask 077 && cat > "$1")
}

# Install the unit from the repo, enable it for boot, restart it on this commit's code.
restart_unit() {
  local unit="$1" file="$2"
  sudo install -m 644 "$file" "/etc/systemd/system/$unit"
  sudo systemctl daemon-reload
  sudo systemctl enable "$unit"
  sudo systemctl restart "$unit"
}

step "Deploying $(git -C "$REPO_DIR" rev-parse HEAD)"

step "Prerequisites"
if ! command -v docker >/dev/null; then
  sudo apt-get update -q
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io
  sudo systemctl enable --now docker
fi
if [ ! -x "$UV" ]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
# Ubuntu's apt Node is too old for Next 16, so use the official build.
if [ ! -x "$NODE_DIR/bin/node" ]; then
  curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/node-v$NODE_VERSION-linux-x64.tar.xz" | sudo tar -xJ -C /opt
fi
sudo ln -sf "$NODE_DIR/bin/node" "$NODE_DIR/bin/npm" "$NODE_DIR/bin/npx" /usr/local/bin/

step "PostgreSQL"
# Official image, named volume (data survives the container), published on 127.0.0.1 only.
# POSTGRES_PASSWORD only takes effect the first time the volume is initialised.
if ! sudo docker container inspect "$PG_CONTAINER" >/dev/null 2>&1; then
  sudo --preserve-env=POSTGRES_PASSWORD docker run -d \
    --name "$PG_CONTAINER" \
    --restart unless-stopped \
    -v agropilot-pgdata:/var/lib/postgresql/data \
    -p 127.0.0.1:5432:5432 \
    -e POSTGRES_USER="$PG_USER" \
    -e POSTGRES_DB="$PG_DB" \
    -e POSTGRES_PASSWORD \
    postgres:16
else
  sudo docker start "$PG_CONTAINER" >/dev/null
fi
# -h 127.0.0.1: during first-time init the server is on the socket only, so this waits for the real start.
for i in $(seq 1 60); do
  if sudo docker exec "$PG_CONTAINER" pg_isready -q -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB"; then
    break
  fi
  if [ "$i" -eq 60 ]; then
    echo "PostgreSQL did not become ready" >&2
    sudo docker logs --tail 50 "$PG_CONTAINER" >&2
    exit 1
  fi
  sleep 1
done

# agent-service keeps its conversations in its own database on the same server.
HAS_AGENT_DB="$(sudo docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -tAc "SELECT 1 FROM pg_database WHERE datname = 'agent'")"
if [ "$HAS_AGENT_DB" != "1" ]; then
  sudo docker exec "$PG_CONTAINER" createdb -U "$PG_USER" agent
fi

step "registry-service"
cd "$SERVICES/registry-service"
"$UV" sync --locked
write_env .env <<EOF
DATABASE_URL=postgresql://$PG_USER:$POSTGRES_PASSWORD@127.0.0.1:5432/$PG_DB
AWS_S3_BUCKET=$AWS_S3_BUCKET
AWS_REGION=$AWS_REGION
EOF
# Create and seed the tables on an empty database only (the seed script refuses a non-empty one).
HAS_TABLES="$(sudo docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -tAc "SELECT to_regclass('public.farms') IS NOT NULL")"
if [ "$HAS_TABLES" != "t" ]; then
  "$UV" run --locked python seed_registry_pg.py
fi
restart_unit registry.service registry.service
wait_healthy registry.service http://127.0.0.1:8000/health
# /v1/farms reads the database, so it also proves the connection to PostgreSQL.
wait_healthy registry.service http://127.0.0.1:8000/v1/farms

step "weather-service"
cd "$SERVICES/weather-service"
"$UV" sync --locked
# Provider settings only, no secrets: the committed example is the production config.
write_env .env < .env.example
restart_unit weather.service weather.service
wait_healthy weather.service http://127.0.0.1:8001/health

step "planner-service"
cd "$SERVICES/planner-service"
"$UV" sync --locked
write_env .env <<'EOF'
REGISTRY_URL=http://127.0.0.1:8000
WEATHER_URL=http://127.0.0.1:8001
UPSTREAM_TIMEOUT_SECONDS=10
EOF
restart_unit planner.service planner.service
wait_healthy planner.service http://127.0.0.1:8002/health

step "agent-service"
cd "$SERVICES/agent-service"
"$UV" sync --locked
write_env .env <<EOF
REGISTRY_URL=http://127.0.0.1:8000
PLANNER_URL=http://127.0.0.1:8002
DATABASE_URL=postgresql://$PG_USER:$POSTGRES_PASSWORD@127.0.0.1:5432/agent
MODEL_ID=eu.amazon.nova-pro-v1:0
AWS_REGION=$AWS_REGION
UPSTREAM_TIMEOUT_SECONDS=10
EOF
restart_unit agent.service agent.service
wait_healthy agent.service http://127.0.0.1:8003/health

step "frontend"
cd "$SERVICES/frontend"
write_env .env.local <<'EOF'
REGISTRY_URL=http://127.0.0.1:8000
WEATHER_URL=http://127.0.0.1:8001
PLANNER_URL=http://127.0.0.1:8002
AGENT_URL=http://127.0.0.1:8003
EOF
# One production build per deploy; the unit serves it with npm run start.
npm ci --no-audit --no-fund
npm run build
restart_unit frontend.service frontend.service
wait_healthy frontend.service http://127.0.0.1:3000/

step "Deployed $(git -C "$REPO_DIR" rev-parse HEAD)"
