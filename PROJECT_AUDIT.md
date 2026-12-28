# SharePay — Phase 1 Project Audit (`PROJECT_AUDIT.md`)

**Audit Date:** 2026-12-28  
**Audit Scope:** Phase 1 Read-Only Discovery (Repository, Architecture, Backend, Database, Frontend, Security, QA & Deployment)  
**Repository State:** Git branch `main` (`3c1088a`), clean working tree (`## main...origin/main`)  
**Policy Note:** No application code or production data was modified during Phase 1. No `.env` values or credentials are exposed in this report.

---

## 1. Executive Summary & Overall Assessment

SharePay (*"Share Money. Manage Together."*) is a substantially built, modular **Django 6.1.4 + Django REST Framework 3.18.3 + PostgreSQL + Bootstrap 5** group shared-wallet web application running in strict **Demo Money Only** mode (`DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False`).

It includes strong foundational engineering in several areas:
- 14 well-structured Django models with UUID primary keys (and `BigAutoField` append-only `AuditLog`), database `CheckConstraint`s, partial unique indexes, atomic `select_for_update()` ledger updates, and idempotency keys on financial mutations.
- 27 HTML web views (`26` templates) + 28 API endpoints (`/api/health/` + 27 DRF endpoints), Chart.js analytics, CSV/PDF reports (`ReportLab`), and 18 test classes (`37` test methods) in `core/tests.py`.
- Native Vercel serverless deployment support (`vercel.json`, `api/wsgi.py`, `scripts/vercel_build.sh`) alongside Docker Compose, Render, Nginx, and systemd blueprints.

However, the Phase 1 audit uncovered **significant requirement mismatches, security hardening gaps, concurrency/validation bugs, N+1 query hotspots, and multi-target DevOps inconsistencies** that must be prioritized and repaired in controlled phases before considering the system production-hardened.

---

## 2. Technology Stack & Repository Structure

### 2.1 Verified Stack (`requirements.txt`, `templates/base.html`, `config/settings.py`)
| Layer | Technology | Version / Source |
|---|---|---|
| **Language / Runtime** | Python | `.python-version` = `3.12` (Vercel); `Dockerfile` & `.github/workflows/ci-cd.yml` = `3.14` |
| **Backend Framework** | Django + Django REST Framework | `Django==6.1.4`, `djangorestframework==3.18.3` |
| **Database & Driver** | PostgreSQL + `psycopg` | `psycopg==3.3.10`, `psycopg-binary==3.3.10` |
| **Frontend UI** | Django Templates, Bootstrap 5, Bootstrap Icons, Vanilla JS | Bootstrap `5.3.3` CDN, Bootstrap Icons `1.11.3` CDN, Chart.js `4.4.7` CDN |
| **Static & Media** | WhiteNoise + Django FileSystemStorage | `whitenoise==6.12.0`, `pillow==13.0.0` |
| **PDF Export** | ReportLab | `reportlab==5.1.3` |
| **Async / Cron** | Vercel Cron (`/api/cron/process-recurring/`) + Celery | `celery==5.7.0`, `kombu==5.7.0`, `billiard==4.3.2` |
| **WSGI / App Servers** | Gunicorn (Linux), Waitress (Windows), Vercel Python WSGI | `gunicorn==27.0.1`, `waitress==3.0.2` |

### 2.2 Top-Level Repository Map
- `config/` — Django project settings (`settings.py`), root URLs (`urls.py`), Celery app (`celery.py`), WSGI/ASGI (`wsgi.py`, `asgi.py`).
- `core/` — Single Django domain app containing `models.py`, `migrations/` (`0001`–`0009`), `services.py`, `forms.py`, `views.py`, `api_views.py`, `serializers.py`, `permissions.py`, `security.py`, `tokens.py`, `tasks.py`, `context_processors.py`, `admin.py`, `urls.py`, `tests.py`, and `management/commands/` (`ensure_default_admin.py`, `process_recurring_payments.py`).
- `api/` — Vercel Python entrypoint (`wsgi.py`).
- `templates/` — `base.html`, `layouts/app_shell.html`, `partials/`, `403.html`, `404.html`, `500.html`, and 19 `templates/core/*.html` views.
- `static/` — `css/styles.css`, `js/app.js`, `img/sharepay-logo.svg`.
- `scripts/` & `deploy/` — `vercel_build.sh`, `deploy.sh`, `backup_postgres.sh`, `backup_postgres.ps1`, `nginx.conf`, and systemd unit files.
- Root deployment/docs — `vercel.json`, `.python-version`, `Dockerfile`, `docker-compose.yml`, `render.yaml`, `Procfile`, `.github/workflows/ci-cd.yml`, `README.md`, `DEPLOYMENT.md`, `.env.example`, `.gitignore`.
- Stranded/Legacy Artifacts — empty `package-lock.json` (`"packages": {}` with no `package.json`), legacy `logs/sharedvault.log`.

---

## 3. Stated Requirements vs. Current Implementation

| Requirement | Status | Audit Observation |
|---|---|---|
| Registration, Login, Forgot/Reset Password, Profiles | **Implemented (with gaps)** | Working flows (`core/views.py`), but profile email change skips re-verification (`views.py:2146-2155`) and `mfa_enabled` toggle is UI-only (`core/models.py:41`). |
| Shared Account Creation, Owner & Member Management | **Implemented (bug on removal)** | Owner role, single active Admin DB constraint, invite codes/links exist; **bug:** removed (`SUSPENDED`) members can re-join via `join_group_by_code` or invite link (`services.py:1123-1127, 1339-1342`). |
| **Maximum 10 Members per Shared Account** | **Spec Mismatch** | Currently allows **10–20 members** with default **20** (`Group.max_members=20` at `core/models.py:135`, DB constraint `chk_group_max_members_10_to_20`, `CreateGroupForm` `min_value=10, max_value=20`). |
| Shared Account Dashboard & Balance Visibility | **Implemented** | Active members (`OWNER`/`ADMIN`/`MEMBER`/`VIEWER`) see wallet summary; outsiders blocked with `403` + `AuditLog`. |
| Simulated Deposits & Transfers; Mandatory Payment Reason; Sender/Receiver | **Partial (External Payouts vs Internal Transfers)** | Simulated deposits (`ContributionRequest` / `deposit_to_group_wallet`) and outbound expense payments (`PaymentRequest` with mandatory 7 payment reasons, counterparty, initiator/approver) work. `ACH` pending deposits have no clearing flow, and there is **no member-to-member / wallet-to-wallet internal transfer UI**. |
| Transaction History & Notifications | **Implemented (with minor bugs)** | Immutable ledger (`SETTLED`), search/filters, CSV/PDF exports, reversals; N+1 query in reversal lookup; notification preference booleans ignored; CSV lacks formula-injection sanitization. |
| **Member Communication / Chat** | **Missing Feature** | **No group chat, direct messaging, or transaction discussion exists.** Only one-way `Notification` alerts and **admin-only** group announcements (`notifications.html:121-174`). |
| Admin Dashboard | **Implemented (with access/UX gaps)** | Platform admin dashboard (`admin-portal/`) and group admin controls (`group-admin/`) work; sidebar exposes restricted links to non-admins causing avoidable `403`s. |
| Mobile & Desktop Support | **Implemented (with UI polish bugs)** | Responsive Bootstrap layout + mobile offcanvas exist; icon-only mobile topbar button lacks `aria-label`, `py-lg-6`/`w-md-auto` invalid classes, horizontal-only wide tables. |

---

## 4. Consolidated Findings by Severity

### Critical Findings
1. **Removed/Suspended Members Can Re-Join (`core/services.py:1123-1127, 1282, 1339-1342`):** `remove_group_member` sets `status=SUSPENDED`, but `join_group_by_code` and `accept_group_invitation` reactivate existing non-`ACTIVE` memberships when an invite code is reused.
2. **DRF API Endpoints Bypass Email Verification (`core/api_views.py`):** 20 DRF endpoints override `IsVerifiedAuthenticated` with `@permission_classes([permissions.IsAuthenticated])`, letting unverified users access/mutate financial, contribution, recurring, and admin endpoints.
3. **Cross-Group Privilege Scope Escalation in Recurring Manual Trigger (`core/views.py:1309-1327`):** `recurring_payments_view` (`action == 'run_due_schedules'`) verifies admin rights on one group, then calls `process_due_recurring_payments_task.delay()` with **no group filter**, executing due schedules platform-wide.
4. **Insecure Default Config Fallbacks (`config/settings.py:50-56`, `ensure_default_admin.py:22-23`):** `SECRET_KEY` falls back to an hardcoded insecure string, `DEBUG` defaults to `True`, and `ensure_default_admin.py` carries fallback default credentials executed during `vercel_build.sh`.
5. **Missing `redis` Python Package (`requirements.txt`):** `docker-compose.yml`, `render.yaml`, and `ci-cd.yml` configure Redis Celery brokers without `redis` in `requirements.txt`.

### High Findings
1. **Max Members Requirement Mismatch (`core/models.py:135, 173-176`, `core/forms.py:243`):** Enforces 10–20 (default 20) instead of maximum 10.
2. **Missing Member Communication / Chat Module:** No member-to-member chat or discussion UI/API/model exists.
3. **Rate Limiting Bypass on Serverless & Multi-Worker (`config/settings.py:249-254`, `core/security.py:16-65`):** `LocMemCache` is isolated per Vercel lambda/Gunicorn worker and uses non-atomic `get`/`incr`; `resend_verification_view` and `reset_password_view` lack rate-limit decorators; several financial/admin DRF views lack `FinancialRateThrottle`.
4. **Idempotency Check Before Row Lock (`core/services.py:103-115, 646-654`):** Concurrent identical `idempotency_key` submissions can pass pre-lock checks and raise unhandled `IntegrityError` (`500`). Also `reverse_settled_transaction` (`services.py:1727-1729`) accepts empty keys and does not assert matching target `Transaction`.
5. **Email Change Without Re-Verification (`core/views.py:2146-2155`):** Changing account email keeps `is_email_verified=True`.
6. **Silent Form Failures on Modal & Wallet Forms (`views.py`, `shared_wallet.html`, `contributions.html`, `user_dashboard.html`, `group_dashboard.html`, `group_admin_controls.html`):** Invalid form submissions reload cleanly with no error banner/field errors.
7. **Loading Overlay Freeze Bug (`static/js/app.js:152-160` + `register.html:161-173`):** Mismatched passwords on `#registerForm` trigger `#spLoadingOverlay` before `e.preventDefault()`, locking the screen.
8. **Ephemeral/Unserved Media in Production (`config/settings.py:237`, `config/urls.py:27-28`):** Avatars in `/tmp/sharepay_media` vanish on serverless cold starts and return `404` whenever `DEBUG=False` without Nginx.
9. **Multi-Process Log Rotation Contention (`docker-compose.yml`):** Gunicorn workers + Celery worker + Beat share one `RotatingFileHandler` volume.
10. **Spoofable `X-Forwarded-For` Client IP (`core/security.py:9-13`, `core/views.py:104-108`):** Unconditionally trusts leftmost IP header for audit logs and rate limits.

### Medium & Low Findings (Summary)
- `SpendingLimit.required_admin_approvals` is stored/editable but ignored (`services.py:803-889`); string `"false"` evaluates `True` via `bool(...)` in `api_views.py:636-639`; invalid UUID GET/POST params raise unhandled `ValidationError` (`500`); reversed `PaymentRequest` rows still count toward spending caps; `execute_recurring_payment` advances `next_run_date` on failed runs; mixed-currency sums prepend `$`; unverified `ACH` deposits remain stuck in `pending_balance`; CSV exports lack formula-injection escaping; `health_check` leaks DB engine/name/error strings; `AuditLogAdmin` permits queryset deletes; 5 N+1 query loops; accessibility (`for=`/`id=`, focus ring, contrast, missing SRI hashes on CDNs); Python version drift (`3.12` vs `3.14`); lack of automated CI `--deploy` checks, E2E Playwright tests, or pre-deploy rollback.

---

## 5. Approval Gate for Phase 1

Per Phase 1 instructions, **no fixes have been implemented**. Please review this audit alongside `SYSTEM_ARCHITECTURE.md`, `EXISTING_FEATURES.md`, `TECHNICAL_DEBT.md`, and `REMEDIATION_PLAN.md`, and confirm your priorities/decisions (especially on the `max_members=10` rule, chat scope, and internal transfer scope) before Phase 2+ remediation begins.
