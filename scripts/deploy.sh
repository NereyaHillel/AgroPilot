#!/usr/bin/env bash
# Deploy the whole stack on the EC2 instance with compose.yaml and the images ci pushed for
# DEPLOY_SHA. .github/workflows/deploy.yaml copies this script and compose.yaml to the instance
# and runs it. Works on a clean Ubuntu instance (installs only Docker) and on one deployed many
# times before.
#
# S3 and Bedrock access come from the instance role; no AWS keys are written anywhere. Containers
# reach the role only if the instance's metadata hop limit is at least 2.

set -euo pipefail

: "${DEPLOY_SHA:?DEPLOY_SHA is not set}"
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}"
: "${DOCKERHUB_USER:?DOCKERHUB_USER is not set}"
: "${AWS_S3_BUCKET:?AWS_S3_BUCKET is not set}"
: "${AWS_REGION:?AWS_REGION is not set}"
# It goes into DATABASE_URL, so keep it URL-safe.
if ! [[ "$POSTGRES_PASSWORD" =~ ^[A-Za-z0-9]+$ ]]; then
  echo "POSTGRES_PASSWORD must contain only letters and digits" >&2
  exit 1
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."  # the folder with compose.yaml

step() { echo; echo "==> $*"; }

compose() { sudo docker compose "$@"; }

# Write stdin to an env file, from scratch, readable only by ubuntu.
write_env() {
  mkdir -p "$(dirname "$1")"
  rm -f "$1"  # an existing file would keep its old permissions
  (umask 077 && cat > "$1")
}

step "Docker"
if ! command -v docker >/dev/null || ! sudo docker compose version >/dev/null 2>&1; then
  sudo apt-get update -q
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io docker-compose-v2
  sudo systemctl enable --now docker
fi

step "Settings"
# compose.yaml itself sets the addresses of the services and the databases.
write_env .env <<ENV
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
DOCKERHUB_USER=$DOCKERHUB_USER
IMAGE_TAG=$DEPLOY_SHA
ENV
write_env services/registry-service/.env <<ENV
AWS_S3_BUCKET=$AWS_S3_BUCKET
AWS_REGION=$AWS_REGION
ENV
write_env services/weather-service/.env <<'ENV'
PROVIDER_BASE_URL=https://api.open-meteo.com
PROVIDER_TIMEOUT_SECONDS=5
PROVIDER_RETRIES=2
PROVIDER_RETRY_PAUSE_SECONDS=0.5
FRESH_SECONDS=10800
MAX_STALE_SECONDS=86400
ENV
write_env services/planner-service/.env <<'ENV'
UPSTREAM_TIMEOUT_SECONDS=10
ENV
write_env services/agent-service/.env <<ENV
MODEL_ID=eu.amazon.nova-pro-v1:0
AWS_REGION=$AWS_REGION
UPSTREAM_TIMEOUT_SECONDS=10
ENV

# Up to and including the credentials check, the running stack is left alone.
step "Images for $DEPLOY_SHA"
compose pull --quiet

step "AWS credentials inside a container"
if ! compose run --rm --no-deps -T registry \
  python -c 'import boto3, sys; sys.exit(boto3.Session().get_credentials() is None)'; then
  echo "Containers cannot get the instance role's credentials." >&2
  echo "Check that the instance has its role and a metadata hop limit of 2:" >&2
  echo "  aws ec2 modify-instance-metadata-options --instance-id <id> --http-put-response-hop-limit 2" >&2
  exit 1
fi

# Once per instance: move from the stack before Compose (systemd units and one PostgreSQL 16
# container) and copy its data. The old container and its volume are stopped, never deleted.
# Until everything is healthy, any failure brings the old stack back, and the next deploy
# copies again from scratch. Delete this block once the instance has moved.
OLD_PG=agropilot-postgres
OLD_UNITS=(frontend.service agent.service planner.service weather.service registry.service)
MIGRATED="$HOME/.agropilot-on-compose"
MIGRATING=false
on_failure() {
  echo "The move to Compose failed: starting the old stack again" >&2
  compose down || true
  sudo systemctl start "${OLD_UNITS[@]}" || true
}
if [ ! -e "$MIGRATED" ] && sudo docker container inspect "$OLD_PG" >/dev/null 2>&1; then
  step "Moving the data from $OLD_PG"
  MIGRATING=true
  trap on_failure EXIT
  # Stopped first, so nothing is written after the copy.
  sudo systemctl stop "${OLD_UNITS[@]}"
  compose up -d --wait --wait-timeout 120 db agent-db
  dump() { sudo docker exec "$OLD_PG" pg_dump -U agropilot --clean --if-exists --no-owner --no-privileges "$1"; }
  dump registry | compose exec -T db psql -q -1 -v ON_ERROR_STOP=1 -U agropilot -d registry >/dev/null
  dump agent | compose exec -T agent-db psql -q -1 -v ON_ERROR_STOP=1 -U agent -d agent >/dev/null
fi

step "Registry tables"
compose up -d --wait --wait-timeout 120 db
# Create and seed the tables on an empty database only (the seed script refuses a non-empty one).
HAS_TABLES="$(compose exec -T db psql -U agropilot -d registry -tAc "SELECT to_regclass('public.farms') IS NOT NULL")"
if [ "$HAS_TABLES" != "t" ]; then
  compose run --rm -T registry python seed_registry_pg.py
fi

step "Services"
# --wait fails unless every healthcheck passes, so a crash on startup is a red deploy. The timeout
# is a limit for a container that never settles.
# /v1/farms reads the database, which /health does not.
if ! compose up -d --remove-orphans --wait --wait-timeout 120 ||
  ! curl -fsS -o /dev/null --max-time 10 http://127.0.0.1:8000/v1/farms; then
  echo "The stack is not healthy" >&2
  compose ps -a >&2
  compose logs --tail 50 >&2
  exit 1
fi
compose ps

if "$MIGRATING"; then
  trap - EXIT
  touch "$MIGRATED"
  # Not started at boot any more. The old volume, agropilot-pgdata, stays as a backup.
  sudo systemctl disable "${OLD_UNITS[@]}"
  sudo docker stop "$OLD_PG" >/dev/null
fi

step "Removing images no container uses"
sudo docker image prune -af >/dev/null

step "Deployed $DEPLOY_SHA"
