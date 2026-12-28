# SharePay — Troubleshooting Guide (`TROUBLESHOOTING.md`)

---

## 1. Deployment & Runtime Issues

| Symptom | Likely Cause & Resolution |
|---|---|
| `ImproperlyConfigured: SECRET_KEY must be explicitly configured` | `DEBUG=False` requires a strong non-default `SECRET_KEY` environment variable. Generate one with Django's `get_random_secret_key()`. |
| `ImproperlyConfigured: Real-money payments cannot be enabled` | `DEMO_MONEY_ONLY=True` and `REAL_MONEY_PAYMENTS_ENABLED=False` are enforced at startup. Keep demo-only mode active. |
| `ValueError: Unable to configure logger 'django'` | Clean `LOG_LEVEL` in env vars (e.g., `INFO` without leading tabs/spaces). `config/settings.py` strips whitespace automatically. |
| Vercel `/api/health/` returns `503` (`database_status: "unavailable"`) | Neon DB suspended, credentials rotated without updating `DATABASE_URL`, or SSL mismatch. Ensure `DATABASE_URL` includes `?sslmode=require` and redeploy. |
| Celery worker fails to connect to Redis in Docker/Render | Install worker dependencies with `pip install -r requirements-worker.txt` (includes `redis>=6.4.0,<9.0.0` & `packaging==26.3`). |

---

## 2. Authentication & UI Issues

| Symptom | Resolution |
|---|---|
| User prompted for `/login/2fa/` and lost authenticator app | Clear/reset `mfa_enabled=False` / `mfa_secret=''` via Platform Admin `/admin-portal/` or Django shell/admin if locked out, then re-enroll on `/profile/`. |
| Static CSS/JS updates not visible after deploy | Run `python manage.py collectstatic --noinput` (handled automatically in `scripts/vercel_build.sh`) and bump cache query param in `templates/base.html`. |
| Uploaded avatars disappear on Vercel after redeploys | Serverless `/tmp/sharepay_media` is ephemeral across lambdas; attach external object storage (S3 / Vercel Blob) for durable user uploads. |
| Local `runserver` port `8000` conflict | Stop orphaned Python processes or run on an alternate port (`manage.py runserver 127.0.0.1:8001`). |
