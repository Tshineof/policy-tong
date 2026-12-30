#!/usr/bin/env bash
# Policy Tong (政策通) I1 PostgreSQL Backup Script
# Supports Docker Compose service (`db`) or direct PostgreSQL connection (PGHOST/PGPORT/PGUSER/PGDATABASE).
# Produces compressed custom-format dump (.dump) + SHA-256 checksum (.sha256) with 0600 permissions.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-.env}"
USE_DOCKER="${USE_DOCKER:-auto}"
POSTGRES_USER="${POSTGRES_USER:-policy_tong}"
POSTGRES_DB="${POSTGRES_DB:-policy_tong}"

COMPOSE_ARGS=(-f "$COMPOSE_FILE")
if [[ -f "$ENV_FILE" ]]; then
  COMPOSE_ARGS=(--env-file "$ENV_FILE" -f "$COMPOSE_FILE")
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/policy_tong_${POSTGRES_DB}_${TIMESTAMP}.dump"
SHA_FILE="${OUT_FILE}.sha256"

should_use_docker() {
  if [[ "$USE_DOCKER" == "true" ]]; then
    return 0
  elif [[ "$USE_DOCKER" == "false" ]]; then
    return 1
  fi
  command -v docker >/dev/null 2>&1 && docker compose "${COMPOSE_ARGS[@]}" ps --status running db 2>/dev/null | grep -q "db"
}

echo "[backup] Starting backup of database '${POSTGRES_DB}' -> ${OUT_FILE}"

if should_use_docker; then
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --compress=6 --no-owner --no-acl \
    > "$OUT_FILE"
else
  pg_dump -U "${PGUSER:-$POSTGRES_USER}" -d "${PGDATABASE:-$POSTGRES_DB}" \
    --format=custom --compress=6 --no-owner --no-acl \
    > "$OUT_FILE"
fi

chmod 600 "$OUT_FILE"
sha256sum "$OUT_FILE" > "$SHA_FILE"
chmod 600 "$SHA_FILE"

SIZE_BYTES="$(wc -c < "$OUT_FILE" | tr -d ' ')"
if [[ "$SIZE_BYTES" -lt 100 ]]; then
  echo "[backup] ERROR: Backup file is unexpectedly small (${SIZE_BYTES} bytes)." >&2
  exit 1
fi

echo "[backup] Completed: ${OUT_FILE} (${SIZE_BYTES} bytes)"
echo "[backup] SHA-256: $(cut -d' ' -f1 "$SHA_FILE")"

if [[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] && [[ "$RETENTION_DAYS" -gt 0 ]]; then
  find "$BACKUP_DIR" -maxdepth 1 -type f \( -name "policy_tong_*.dump" -o -name "policy_tong_*.dump.sha256" \) \
    -mtime +"$RETENTION_DAYS" -delete
fi
