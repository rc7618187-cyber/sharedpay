# SharePay — Infrastructure, Security, UI & Hardening Results Report (`SYSTEM_HARDENING_REPORT.md`)

**Date:** 2026-12-28  
**Branch:** `main`  
**Stack Audited:** Django `6.1.4`, DRF `3.18.3`, PostgreSQL (`psycopg 3.3.10`), Bootstrap `5.3.3`, Chart.js `4.4.7`, ReportLab `5.1.3`, WhiteNoise `6.12.0`, Nginx (`deploy/nginx.conf`), Gunicorn/Waitress, Vercel Serverless (`vercel.json`)

---

## 1. Master Pass / Fail Verification Matrix

| Category Checked | Patch / Verification Performed | Result | Evidence |
|---|---|---|---|
| **Load Balancing & Server Ports** | Hardened `deploy/nginx.conf` upstream (`least_conn`, `max_fails=3 fail_timeout=30s`, `keepalive 32`, `gzip on`, `proxy_http_version 1.1`, `10s/60s` timeouts, `/api/health/` fast probe, Port `80` → `443` redirect). Verified local Port `8000` (`runserver`), Procfile `${PORT:-8000}`, and Vercel Edge `443`. | **PASS** | [nginx.conf](deploy/nginx.conf), [Procfile](Procfile), [docker-compose.yml](docker-compose.yml) |
| **Backend Response & Data Response** | Enabled `django.middleware.gzip.GZipMiddleware`; added `db_latency_ms` & `status` to `/api/health/` without leaking DB secrets; added `settlement_plan` & per-transaction PDF receipts (`/transactions/<uuid>/receipt/`). | **PASS** | `core/views.py`, `core/api_views.py`, `56 / 56` tests |
| **Frontend Load & Website Response** | WhiteNoise `CompressedStaticFilesStorage`, static cache-busting (`styles.css?v=20261231`, `app.js?v=20261231`), zero-CDN-JS inline SVG QR generation (`qrcode`), and Chart.js `<canvas>` ARIA markup. | **PASS** | `config/settings.py`, browser network HTTP `200` |
| **HTTPS & Cache Protection** | Automatic `IS_SERVERLESS` (`VERCEL`) defaults for `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True`, `SECURE_HSTS_SECONDS=31536000`; `SecurityHeadersMiddleware` sets per-request CSP nonces, `Permissions-Policy`, and `Cache-Control: no-store, no-cache, must-revalidate, private` on authenticated/API responses. | **PASS** | `config/settings.py`, `core/middleware.py` |
| **Revoke Controls** | Added `revoke_group_invitation` + `"Revoke"` UI button (`/group/`) + `POST /api/groups/<id>/invitations/<inv_id>/revoke/`; added `revoke_other_user_sessions` on `/profile/` & automatically on password reset; enforced `SUSPENDED` self-rejoin blocks & `403` isolation. | **PASS** | `core/services.py`, `core/views.py`, `core/api_views.py` |
| **Buttons Overpressed & Progress UI** | Added `lockSubmittingForm()` / `unlockSubmittingForms()` in `static/js/app.js` setting `form.dataset.submitting="true"`, disabling submit buttons with `"Processing..."` spinner, and resetting cleanly on `pageshow` (`bfcache`) or validation failure. | **PASS** | [app.js](static/js/app.js) |
| **Password Errors & Toggles** | Added `[data-toggle-password]` eye buttons on `/profile/` (`#curPwd`, `#newPwd`, `#confirmNewPwd`), `"Sign out all other devices"` option, top summary alert + inline field errors on `update_password` & `reset_password_view`, and verified RFC 6238 TOTP MFA `/login/2fa/` with QR SVG. | **PASS** | `templates/core/profile.html`, `templates/core/reset_password.html` |
| **Web Page Errors & Portal Error Handling** | Created branded `templates/400.html` alongside `403.html`, `404.html`, `500.html`; `_get_object_or_404_uuid` guards all admin/member POST UUIDs; `@rate_limit_post` added to `user_dashboard` & `group_dashboard`. | **PASS** | `templates/400.html`, `core/views.py` |
| **UI Design, Modals & Timeline Workflow** | Added **"Recent Activity Timeline"** card on `/dashboard/`, **"Equalization Settle-Up Plan (Who Owes Whom)"** on `/analytics/`, and hoisted Bootstrap `.modal` elements to `document.body` + solid `#ffffff` dialog `z-index: 1065` fixing backdrop bleed-through. | **PASS** | `templates/core/user_dashboard.html`, `templates/core/analytics.html`, `static/js/app.js`, `static/css/styles.css` |

---

## 2. Production & Infrastructure Notes (Vercel / External Cloud)
- **Vercel Serverless Edge:** Automatically runs migrations (`scripts/vercel_build.sh`), serves HTTPS (`443`), compressed WhiteNoise static files, and daily cron hooks (`/api/cron/process-recurring/`).
- **Optional External Services:** Shared cross-lambda Redis cache (`REDIS_URL` / `KV_URL`) and durable media storage (`AWS_STORAGE_BUCKET_NAME` + `requirements-cloud.txt`) are wired in `config/settings.py` and activate automatically when provisioned in Vercel Environment Variables.
