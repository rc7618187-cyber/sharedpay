# SharePay — Production Deployment Guide

> [!IMPORTANT]
> **Demo Money Policy:** SharePay (*Share Money. Manage Together.*) operates in **Demo Money Only** mode (`DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False`). Attempting to enable `REAL_MONEY_PAYMENTS_ENABLED=True` raises `ImproperlyConfigured` at startup until all required legal, regulatory, KYC/AML, and payment-gateway licensing arrangements are completed.

---

## 1. Prerequisites
- **Python:** 3.12+ (verified on Python 3.14.6)
- **PostgreSQL:** 16+ or 17+ running with a dedicated database & strong credentials
- **Redis:** 7+ (for Celery Worker & Celery Beat in multi-worker production)
- **Reverse Proxy / TLS:** Nginx with Let's Encrypt (Certbot) or cloud load balancer terminating HTTPS

---

## 2. Step-by-Step Server Setup

### Step 1: Clone & Install Python Dependencies
```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.txt
# For non-Vercel deployments running Celery Worker + Celery Beat with Redis:
# pip install -r requirements-worker.txt
```

### Step 2: Configure Environment Variables (`.env`)
Copy `.env.example` to `.env` and populate production secrets:
```bash
cp .env.example .env
```
Generate a cryptographic `SECRET_KEY`:
```bash
python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```
Set the following mandatory variables in `.env`:
- `SECRET_KEY=<generated-50+-char-key>`
- `DEBUG=False`
- `ALLOWED_HOSTS=your-domain.com,www.your-domain.com`
- `CSRF_TRUSTED_ORIGINS=https://your-domain.com,https://www.your-domain.com`
- `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_CONN_MAX_AGE=60`, `DB_SSLMODE=require` (or `prefer`)
- `SECURE_SSL_REDIRECT=True`
- `SESSION_COOKIE_SECURE=True`
- `CSRF_COOKIE_SECURE=True`
- `SECURE_HSTS_SECONDS=31536000`
- `SECURE_HSTS_INCLUDE_SUBDOMAINS=True`
- `SECURE_HSTS_PRELOAD=True`
- `CELERY_BROKER_URL=redis://127.0.0.1:6379/0`
- `CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0`
- `CELERY_TASK_ALWAYS_EAGER=False`
- `REDIS_URL` (or `KV_URL` / `UPSTASH_REDIS_URL`) — optional distributed Redis cache for shared rate limiting & MFA replay protection across multiple lambdas/workers
- `AWS_STORAGE_BUCKET_NAME` (+ `AWS_S3_ENDPOINT_URL`, `AWS_S3_REGION_NAME`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` with `requirements-cloud.txt`) — optional S3 / Cloudflare R2 durable media storage
- `DEMO_MONEY_ONLY=True`
- `REAL_MONEY_PAYMENTS_ENABLED=False`

### Step 3: Initialize PostgreSQL Database & Run Migrations
```bash
python manage.py check --deploy
python manage.py migrate --noinput
python manage.py createsuperuser
```

### Step 4: Collect Static Files & Prepare Media Directory
Static assets are compressed and served via **WhiteNoise** (`STATIC_ROOT = BASE_DIR / 'staticfiles'`) or directly by Nginx (`deploy/nginx.conf`). Uploaded user avatars and media reside in `MEDIA_ROOT` (`media/`).
```bash
python manage.py collectstatic --noinput
mkdir -p media logs backups
```

### Step 5: Start Application, Celery Worker & Celery Beat

#### Option A: Linux Production (Gunicorn + Nginx + Celery)
1. Start Gunicorn WSGI server:
   ```bash
   gunicorn config.wsgi:application --bind 127.0.0.1:8000 --workers 3 --timeout 60 --access-logfile logs/gunicorn-access.log --error-logfile logs/gunicorn-error.log
   ```
2. Start Celery Worker & Celery Beat (for hourly due recurring payments & daily reminders):
   ```bash
   celery -A config worker --loglevel=info
   celery -A config beat --loglevel=info
   ```
3. Copy `deploy/nginx.conf` to `/etc/nginx/sites-available/sharepay`, update `your-domain.com` and certificate paths, obtain TLS certs via Certbot, and reload Nginx:
   ```bash
   sudo ln -s /etc/nginx/sites-available/sharepay /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   ```

#### Option B: Windows Server Production (Waitress)
```powershell
.\.venv\Scripts\waitress-serve.exe --host=127.0.0.1 --port=8000 config.wsgi:application
```
Schedule recurring payment checks with Windows Task Scheduler calling:
```powershell
.\.venv\Scripts\python.exe manage.py process_recurring_payments
```

#### Option C: Docker Compose (Full Stack)
```bash
docker compose up -d --build
```
Check health endpoint:
```bash
curl -fsS http://127.0.0.1:8000/api/health/
```
Confirm `"database_status": "connected"`, `"demo_money_only": true`, and `"real_money_payments_enabled": false`.

---

## 3. Database Backups & Disaster Recovery

- **Linux Automated Daily Cron (`scripts/backup_postgres.sh`):**
  ```cron
  0 2 * * * cd /var/www/sharepay && ./scripts/backup_postgres.sh /var/www/sharepay/backups >> /var/www/sharepay/logs/backup.log 2>&1
  ```
- **Windows Automated Backup (`scripts/backup_postgres.ps1`):**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\scripts\backup_postgres.ps1 -BackupDir .\backups -RetentionDays 14
  ```
- **Restore from Backup:**
  ```bash
  sha256sum -c backups/sharepay_shared_account_db_YYYYMMDD_HHMMSS.dump.sha256
  pg_restore -h 127.0.0.1 -U postgres -d shared_account_db --clean --if-exists backups/sharepay_shared_account_db_YYYYMMDD_HHMMSS.dump
  ```

---

## 4. Error & Security Logging

Rotating logs are configured in `config/settings.py` under `logs/`:
- `logs/sharepay.log`: Django warnings/errors, HTTP 500 request tracebacks, and application `core` logs (`5 MB`, `5` backups).
- `logs/security.log`: Django security events (`CSRF`, `DisallowedHost`, suspicious operations).
- In-app `AuditLog` PostgreSQL table records all logins, failed logins, rate-limit violations, unauthorized wallet attempts, role changes, contributions, payments, approvals, reversals, and recurring executions.

---

## 5. CI/CD Automated Pipeline (GitHub Actions)

The workflow in `.github/workflows/ci-cd.yml` automates testing, container builds, and production deployment on every `push` or `pull_request` to `main`/`master`:

1. **`ci` Job:** Starts PostgreSQL 17 and Redis 7 service containers, runs `makemigrations --check --dry-run`, `manage.py check`, `migrate --noinput`, `collectstatic --noinput`, and all 35 tests (`manage.py test core --verbosity=2`) with `DEMO_MONEY_ONLY=True` and `REAL_MONEY_PAYMENTS_ENABLED=False`.
2. **`docker` Job:** Builds the image from `Dockerfile` and pushes to GitHub Container Registry (`ghcr.io/<owner>/<repo>:latest` & `:sha-...`) on branch pushes.
3. **`deploy-ssh` / `deploy-webhook` Jobs:** Optional automated production deployment after `ci` and `docker` pass.

### Required GitHub Repository Variables & Secrets

- **For SSH VPS Deployment (`scripts/deploy.sh`):**
  - Repository Variable: `ENABLE_SSH_DEPLOY` = `true`
  - Repository Secrets: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, optional `DEPLOY_PORT` (default `22`), optional `DEPLOY_PATH` (default `/var/www/sharepay`)
- **For Webhook PaaS Deployment (Render / Railway / Fly):**
  - Repository Variable: `ENABLE_WEBHOOK_DEPLOY` = `true`
  - Repository Secret: `DEPLOY_WEBHOOK_URL`

---

## 6. Cloud Blueprint (`render.yaml`) & Linux Systemd Services

- **1-Click Render Blueprint (`render.yaml`):** Provisions PostgreSQL (`sharepay-db`), Redis (`sharepay-redis`), Web Service (`sharepay-web` via Gunicorn + `DATABASE_URL` + `/api/health/`), and Celery Worker + Beat (`sharepay-celery-worker`).
- **Ubuntu/Debian Systemd Units (`deploy/systemd/`):** Copy `sharepay-web.service`, `sharepay-celery.service`, and `sharepay-celerybeat.service` into `/etc/systemd/system/`, run `sudo systemctl daemon-reload && sudo systemctl enable --now sharepay-web sharepay-celery sharepay-celerybeat`, and front with `deploy/nginx.conf`.
- **Production SMTP:** When `DEBUG=False`, `config/settings.py` automatically switches `MAILERS['default']` to Django's SMTP backend configured via `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and `EMAIL_USE_TLS`.

---

## 7. Vercel-Only Serverless Deployment (`vercel.json` + `api/wsgi.py`)

SharePay includes native Vercel support (`vercel.json`, `api/wsgi.py`, `scripts/vercel_build.sh`):
- **Serverless Safety:** When `VERCEL=1` is detected, `config/settings.py` uses console `StreamHandler` logging (avoiding read-only filesystem writes), `/tmp/sharepay_media` for temporary media, `WhiteNoise` for static files, and auto-allows `.vercel.app`.
- **PostgreSQL Connection:** Connect a Vercel Postgres / Neon / Supabase PostgreSQL database (`POSTGRES_URL` or `DATABASE_URL`).
- **Automated Recurring Demo Payments:** Vercel Cron (`crons` in `vercel.json`) triggers `/api/cron/process-recurring/` daily at `08:00 UTC` authenticated via `CRON_SECRET`.
- **Required Vercel Environment Variables:**
  - `SECRET_KEY`, `DEBUG=False`, `DATABASE_URL` (or `POSTGRES_URL`), `CRON_SECRET`
  - `SECURE_SSL_REDIRECT=True`, `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True`, `SECURE_HSTS_SECONDS=31536000`
  - `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS=True`
  - `DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False`



