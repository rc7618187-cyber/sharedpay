#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="${1:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

DB_NAME="${DB_NAME:-shared_account_db}"
DB_USER="${DB_USER:-postgres}"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"
export PGPASSWORD="${DB_PASSWORD:-postgres}"

mkdir -p "$BACKUP_DIR"
TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"
OUT_FILE="${BACKUP_DIR}/sharepay_${DB_NAME}_${TIMESTAMP}.dump"

pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -F c -b -f "$OUT_FILE" "$DB_NAME"
sha256sum "$OUT_FILE" > "${OUT_FILE}.sha256"

find "$BACKUP_DIR" -type f -name "*.dump*" -mtime +"$RETENTION_DAYS" -delete
echo "Backup completed cleanly: $OUT_FILE"
