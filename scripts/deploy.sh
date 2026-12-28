#!/usr/bin/env bash
set -euo pipefail

# Zero-downtime deployment script for SharePay on Docker Compose
echo "[SharePay Deploy] Pulling latest code..."
git pull --ff-only

echo "[SharePay Deploy] Creating pre-deployment PostgreSQL backup..."
mkdir -p backups logs
if docker compose ps --status running db | grep -q db; then
  docker compose exec -T db pg_dump -U "${DB_USER:-postgres}" -F c "${DB_NAME:-shared_account_db}" > "backups/sharepay_predeploy_$(date -u +%Y%m%d_%H%M%S).dump" || true
fi

echo "[SharePay Deploy] Building & restarting containers..."
docker compose build --pull
docker compose up -d --remove-orphans

echo "[SharePay Deploy] Applying migrations & collecting static assets..."
docker compose exec -T web python manage.py migrate --noinput
docker compose exec -T web python manage.py collectstatic --noinput

echo "[SharePay Deploy] Verifying /api/health/..."
sleep 3
docker compose exec -T web python -c "import json, urllib.request; data=json.loads(urllib.request.urlopen('http://127.0.0.1:8000/api/health/').read().decode()); assert data['database_status']=='connected' and data['demo_money_only'] is True and data['real_money_payments_enabled'] is False, data; print('HEALTH_OK:', data)"

echo "[SharePay Deploy] Completed cleanly."
