#!/usr/bin/env bash
# Policy Tong (政策通) I1 PostgreSQL Restore & Verification Script
# Verifies SHA-256 checksum, restores a custom-format dump safely, and verifies pgvector + alembic_version.
#
# Usage:
#   # Restore into a fresh verification database (safe, non-destructive):
#   ./deploy/scripts/restore_db.sh backups/policy_tong_policy_tong_20300110T020000Z.dump --target-db policy_tong_restore_check
#
#   # Overwrite existing database (requires explicit --confirm-overwrite):
#   ./deploy/scripts/restore_db.sh backups/policy_tong_policy_tong_20300110T020000Z.dump --confirm-overwrite
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <dump_file> [--target-db <db_name>] [--confirm-overwrite]" >&2
  exit 2
fi

DUMP_FILE="$1"
shift

COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-.env}"
USE_DOCKER="${USE_DOCKER:-auto}"
POSTGRES_USER="${POSTGRES_USER:-policy_tong}"
TARGET_DB="${POSTGRES_DB:-policy_tong}"
CONFIRM_OVERWRITE="false"
CREATE_IF_MISSING="false"

COMPOSE_ARGS=(-f "$COMPOSE_FILE")
if [[ -f "$ENV_FILE" ]]; then
  COMPOSE_ARGS=(--env-file "$ENV_FILE" -f "$COMPOSE_FILE")
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-db)
      TARGET_DB="$2"
      CREATE_IF_MISSING="true"
      shift 2
      ;;
    --confirm-overwrite)
      CONFIRM_OVERWRITE="true"
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "$DUMP_FILE" ]]; then
  echo "[restore] ERROR: Dump file not found: $DUMP_FILE" >&2
  exit 1
fi

SHA_FILE="${DUMP_FILE}.sha256"
if [[ -f "$SHA_FILE" ]]; then
  echo "[restore] Verifying SHA-256 checksum..."
  EXPECTED_SHA="$(awk '{print $1}' "$SHA_FILE")"
  ACTUAL_SHA="$(sha256sum "$DUMP_FILE" | awk '{print $1}')"
  if [[ "$EXPECTED_SHA" != "$ACTUAL_SHA" ]]; then
    echo "[restore] ERROR: Checksum mismatch! expected=${EXPECTED_SHA} actual=${ACTUAL_SHA}" >&2
    exit 1
  fi
  echo "[restore] Checksum verified (${ACTUAL_SHA:0:16}...)."
fi

if [[ "$CREATE_IF_MISSING" != "true" && "$CONFIRM_OVERWRITE" != "true" ]]; then
  echo "[restore] Refusing to overwrite primary database '${TARGET_DB}' without --confirm-overwrite." >&2
  echo "[restore] Tip: pass --target-db <isolated_db> for non-destructive restore verification." >&2
  exit 1
fi

should_use_docker() {
  if [[ "$USE_DOCKER" == "true" ]]; then
    return 0
  elif [[ "$USE_DOCKER" == "false" ]]; then
    return 1
  fi
  command -v docker >/dev/null 2>&1 && docker compose "${COMPOSE_ARGS[@]}" ps --status running db 2>/dev/null | grep -q "db"
}

run_psql() {
  local db_name="$1"
  local sql="$2"
  if should_use_docker; then
    docker compose "${COMPOSE_ARGS[@]}" exec -T db psql -U "$POSTGRES_USER" -d "$db_name" -v ON_ERROR_STOP=1 -tAc "$sql"
  else
    psql -U "${PGUSER:-$POSTGRES_USER}" -d "$db_name" -v ON_ERROR_STOP=1 -tAc "$sql"
  fi
}

if [[ "$CREATE_IF_MISSING" == "true" ]]; then
  EXISTS="$(run_psql postgres "SELECT 1 FROM pg_database WHERE datname='${TARGET_DB}'" | tr -d '[:space:]')"
  if [[ "$EXISTS" != "1" ]]; then
    echo "[restore] Creating isolated target database '${TARGET_DB}'..."
    run_psql postgres "CREATE DATABASE \"${TARGET_DB}\""
  fi
fi

run_psql "$TARGET_DB" "CREATE EXTENSION IF NOT EXISTS vector;" >/dev/null

echo "[restore] Restoring ${DUMP_FILE} into '${TARGET_DB}'..."
if should_use_docker; then
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    pg_restore -U "$POSTGRES_USER" -d "$TARGET_DB" --clean --if-exists --no-owner --no-acl --single-transaction \
    < "$DUMP_FILE"
else
  pg_restore -U "${PGUSER:-$POSTGRES_USER}" -d "$TARGET_DB" --clean --if-exists --no-owner --no-acl --single-transaction \
    < "$DUMP_FILE"
fi

# Post-restore sanity verification
EXT_OK="$(run_psql "$TARGET_DB" "SELECT extname FROM pg_extension WHERE extname='vector'")"
ALEMBIC_VER="$(run_psql "$TARGET_DB" "SELECT version_num FROM alembic_version LIMIT 1")"
POLICY_CNT="$(run_psql "$TARGET_DB" "SELECT count(*) FROM policies")"
UNIT_CNT="$(run_psql "$TARGET_DB" "SELECT count(*) FROM retrieval_units")"
VEC_PROBE="$(run_psql "$TARGET_DB" "SELECT '[1,0,0]'::vector <=> '[1,0,0]'::vector")"

echo "[restore] Verification OK: pgvector=${EXT_OK} alembic=${ALEMBIC_VER} policies=${POLICY_CNT} units=${UNIT_CNT} cosine_probe=${VEC_PROBE}"
