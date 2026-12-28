# SharePay — Installation Guide (`INSTALLATION_GUIDE.md`)

**Project:** SharePay — *Share Money. Manage Together.*  
**Stack:** Python 3.12+ (`.python-version` `3.12`), Django `6.1.4`, Django REST Framework `3.18.3`, PostgreSQL (`psycopg 3.3.10`), WhiteNoise `6.12.0`, Bootstrap `5.3.3`, Chart.js `4.4.7`, ReportLab `5.1.3`

---

## 1. Prerequisites
- **Python:** 3.12+ (Vercel default `.python-version` is `3.12`; CI/Docker tested up to `3.14`)
- **PostgreSQL:** 16+ or 17+ running locally or via Neon/RDS (`DATABASE_URL` supported)
- **Git:** For cloning and deployment sync
- **Optional (Non-Vercel Background Workers):** Redis 7+ (`CELERY_BROKER_URL` / `REDIS_URL`)

---

## 2. Local Setup (Windows PowerShell)

```powershell
# 1. Create & activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install base dependencies (or requirements-worker.txt if running Celery + Redis)
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Copy environment template and set local values
Copy-Item .env.example .env

# 4. Run Django migrations, static collection & system checks
.\.venv\Scripts\python.exe manage.py migrate --noinput
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
.\.venv\Scripts\python.exe manage.py check

# 5. Seed optional demo/default admin users
.\.venv\Scripts\python.exe manage.py ensure_default_admin
.\.venv\Scripts\python.exe manage.py seed_demo_data

# 6. Start development server
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

---

## 3. Environment Configuration (`.env`)
Key variables parsed by `config/settings.py`:
- **Core:** `SECRET_KEY`, `DEBUG` (`True` locally, `False` in production), `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`
- **Database:** Either `DATABASE_URL` / `POSTGRES_URL` (takes precedence, used by Neon/Vercel/Render) OR `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_CONN_MAX_AGE`, `DB_SSLMODE`
- **Compliance Guard:** `DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False` (mandatory — startup raises `ImproperlyConfigured` if real money is enabled)
- **Celery / Cache (Optional):** `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `CELERY_TASK_ALWAYS_EAGER`, `REDIS_URL` (switches `CACHES['default']` from `LocMemCache` to `RedisCache`)
- **Cron & Admin:** `CRON_SECRET`, `DEFAULT_ADMIN_EMAIL`, `DEFAULT_ADMIN_PASSWORD`, `TRUSTED_PROXY_COUNT`

---

## 4. Docker Setup
```bash
cp .env.example .env
docker compose up -d --build
```
The container image (`Dockerfile`) installs `requirements-worker.txt` (including `redis`) and starts `web` (Gunicorn), `celery_worker`, `celery_beat`, `db` (`postgres:17-alpine`), and `redis` (`redis:7-alpine`).
