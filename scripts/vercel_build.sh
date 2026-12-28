#!/usr/bin/env bash
set -euo pipefail

echo "[SharePay Vercel Build] Collecting static files..."
python3 manage.py collectstatic --noinput

if [ -n "${DATABASE_URL:-}${POSTGRES_URL:-}${POSTGRES_URL_NON_POOLING:-}" ]; then
  echo "[SharePay Vercel Build] Applying PostgreSQL migrations..."
  python3 manage.py migrate --noinput
  echo "[SharePay Vercel Build] Ensuring default admin account..."
  python3 manage.py ensure_default_admin
else
  echo "[SharePay Vercel Build] Skipping migrations (DATABASE_URL / POSTGRES_URL not set)."
fi
