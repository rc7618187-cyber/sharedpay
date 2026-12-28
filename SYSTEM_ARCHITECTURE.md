# SharePay — System Architecture (`SYSTEM_ARCHITECTURE.md`)

**Generated:** 2026-12-28 (Phase 1 Audit Baseline)

---

## 1. High-Level Architecture Overview

SharePay follows a **Server-Rendered Modular Monolith + REST API** architecture built on **Django 6.1.4** and **Django REST Framework 3.18.3**, backed by **PostgreSQL** and deployed primarily as a **Vercel Serverless Python WSGI application** (with secondary container/VPS blueprints).

```text
+-----------------------------------------------------------------------+
|                         Client Browser (Desktop/Mobile)               |
|  Bootstrap 5.3.3 | Bootstrap Icons | Chart.js 4.4.7 | static/js/app.js|
+---------------------------+-------------------------------------------+
                            | HTTPS (TLS Edge / Proxy)
                            v
+-----------------------------------------------------------------------+
|                     Hosting / Edge Layer                              |
|  Primary: Vercel Edge -> Native Django WSGI (config.wsgi:application) |
|           + Vercel Cron (0 8 * * * -> /api/cron/process-recurring/)   |
|  Secondary: Nginx -> Gunicorn (3 workers) + Celery Worker/Beat + Redis|
+---------------------------+-------------------------------------------+
                            | WSGI
                            v
+-----------------------------------------------------------------------+
|                       Django Application (`config/`, `core/`)         |
|  SecurityMiddleware -> WhiteNoiseMiddleware (staticfiles/) ->         |
|  SessionMiddleware (DB-backed) -> CommonMiddleware -> CsrfView ->     |
|  AuthenticationMiddleware -> MessageMiddleware -> XFrameOptions       |
|                                                                       |
|  +-----------------------------+   +-------------------------------+  |
|  | Web Views (27 HTML routes)  |   | DRF API (28 JSON routes)      |  |
|  | `core/views.py`, `forms.py` |   | `core/api_views.py`,          |  |
|  | SSR Templates + Chart JSON  |   | `serializers.py`, `permissions` |  |
|  +--------------+--------------+   +---------------+---------------+  |
|                 +-----------------+----------------+                  |
|                                   v                                   |
|  +-----------------------------------------------------------------+  |
|  | Domain & Financial Service Layer (`core/services.py`)           |  |
|  | @transaction.atomic + select_for_update() + Idempotency Keys    |  |
|  | Ledger, Spending Caps, Approvals, Reversals, Recurring, Audit   |  |
|  +--------------------------------+--------------------------------+  |
+-----------------------------------+-----------------------------------+
                                    | psycopg 3.3.10 (TLS / SSL)
                                    v
+-----------------------------------------------------------------------+
|                   PostgreSQL Database (Neon Serverless / PG 17)       |
|  14 Models (`core_user`..`core_auditlog`, `django_session`)           |
|  CheckConstraints, Partial Unique Indexes, Decimal(19,4) Columns      |
+-----------------------------------------------------------------------+
```

---

## 2. Module Responsibilities

| Module / Directory | Responsibility | Architectural Observations |
|---|---|---|
| `config/settings.py` | Environment parsing (`_env*`), DB URL parsing, security middleware/headers, WhiteNoise, DRF defaults, Celery, Compliance Guard, logging | Single settings file parameterized by env vars & `IS_SERVERLESS` (`VERCEL`). |
| `config/urls.py` | Admin mount, `core.urls` mount, `DEBUG`-only static media route | No `/media/` handler when `DEBUG=False` without Nginx. |
| `config/celery.py` & `core/tasks.py` | Celery app + periodic recurring/reminder tasks | Used for worker/beat deployments; Vercel uses HTTP cron instead. |
| `api/wsgi.py` | Re-exports `config.wsgi.application` as `app` | Legacy serverless entrypoint; Vercel CLI 69.8 uses `WSGI_APPLICATION` natively. |
| `core/models.py` | 14 domain models, DB constraints, indexes, immutability hooks on `Transaction` & `AuditLog` | Clean data modeling; `Decimal(19, 4)` used consistently for currency amounts. |
| `core/services.py` | Centralized transactional business logic (~2,400 lines) | Well-isolated from HTTP layer, though large single module (~2,400 LOC) needing minor decomposition over time. |
| `core/views.py` | 27 SSR HTML views + `/api/health/` (~2,300 lines) | Large monolithic views file; several modal form validation branches lack error feedback. |
| `core/api_views.py` & `serializers.py` | 27 DRF function-based API endpoints & serializers | Inconsistent permission decorators override DRF `DEFAULT_PERMISSION_CLASSES`. |
| `core/permissions.py` & `security.py` | DRF permissions, throttle classes, `@rate_limit_post`, IP helper | Relies on `LocMemCache`; IP extraction trusts leftmost `X-Forwarded-For`. |
| `templates/` & `static/` | SSR UI (`base.html`, `app_shell.html`, 19 app pages, 3 error pages) + CSS/JS/SVG | Zero frontend AJAX/SPA coupling; all mutations use classic HTML POSTs with `app.js` utilities. |

---

## 3. Data & Permission Architecture

### 3.1 Dual-Tier Authorization Model
1. **Platform Tier (`User.platform_role`, `is_staff`, `is_superuser`):**
   - `USER`, `PLATFORM_ADMIN`, `SUPER_ADMIN`.
   - Grants access to `/admin-portal/` and Django `/admin/`, including platform-wide wallet freezing (`frozen_by_platform=True`).
   - Auth gated by `@verified_login_required` (`is_authenticated` + `is_email_verified=True`).
2. **Group Tier (`GroupMembership.role`, `GroupMembership.status`):**
   - `OWNER` (full control, transfers/assigns `ADMIN`), `ADMIN` (unique active admin per group via `uniq_one_active_admin_per_group`; manages limits, approvals, freezes, invites, reversals, announcements), `MEMBER` (deposits, payment requests, recurring schedules), `VIEWER` (read-only visibility).

### 3.2 Shared Wallet Ledger & Concurrency Design
- Every `Group` owns a 1:1 `GroupWallet` (`available_balance`, `pending_balance`, `reserved_balance`, `version`) and 1:1 `SpendingLimit`.
- Inbound contributions follow two paths based on `SpendingLimit.require_contribution_approval`:
  - `False`: direct settlement (`CARD`/`WIRE`/`UPI` -> `available_balance`; `ACH` -> `pending_balance`).
  - `True`: creates `ContributionRequest(PENDING_APPROVAL)` -> on admin approval settles into wallet + immutable `Transaction(SETTLED)`.
- Outbound payments (`PaymentRequest`):
  - Validates membership, `can_make_payments`, `member_payments_enabled`, `wallet.status`, single/daily/weekly/monthly caps, and `individual_spending_limit`.
  - Atomically reserves funds (`available_balance -= amount`, `reserved_balance += amount`, creates `Transaction(RESERVE)`).
  - If `amount <= auto_approve_limit`, immediately settles (`reserved_balance -= amount`, `Transaction(PAYOUT, SETTLED)`).
  - Otherwise remains `PENDING_GROUP_APPROVAL` until admin approval (`PAYOUT`) or rejection (`RELEASE` back to `available_balance`).
- **Immutability:** `Transaction.save()` blocks modification after `SETTLED`, and `delete()` raises `ValidationError`. Corrections create linked `Transaction(REVERSAL)` rows (`reversed_transaction` O2O).

---

## 4. Identified Architectural Weaknesses

1. **Per-Instance Rate-Limit Cache (`LocMemCache`):** In serverless (Vercel) and multi-worker WSGI (Gunicorn `--workers 3`), in-memory cache state is not shared, weakening brute-force protection and throttling.
2. **Dual Cron Architecture Divergence:** Celery Beat schedules hourly runs (`config/celery.py`), whereas Vercel Cron runs once daily at `08:00 UTC` (`vercel.json`) inside an HTTP request timeout window with no batching.
3. **Ephemeral Serverless Media:** Uploaded profile images write to `/tmp/sharepay_media` on Vercel and lack object storage (`S3` / Vercel Blob) and production serving routes (`DEBUG=False`).
4. **Synchronous Blocking Email in Auth Requests:** `register_view` and `forgot_password_view` execute SMTP inline with `fail_silently=False`, making availability sensitive to SMTP latency/misconfiguration.
5. **Monolithic Service & View Files:** `core/services.py` (~2,400 LOC) and `core/views.py` (~2,300 LOC) group all domains in single modules, increasing review/merge friction.
6. **Missing Messaging / Realtime Domain Layer:** No model, service, or transport exists for member communication/chat (`config/asgi.py` has standard Django ASGI only).
