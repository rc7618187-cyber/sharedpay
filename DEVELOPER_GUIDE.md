# SharePay — Developer Guide (`DEVELOPER_GUIDE.md`)

---

## 1. Repository Layout
- `config/` — Django settings (`settings.py`), root URLs (`urls.py`), WSGI/ASGI entrypoints, Celery config (`celery.py`)
- `core/` — Core application package:
  - `models.py` — 15 database models (`User`, `UserProfile`, `Group`, `GroupMembership`, `GroupWallet`, `Transaction`, `ContributionRequest`, `PaymentRequest`, `SpendingLimit`, `RecurringPayment`, `RecurringPaymentExecution`, `Notification`, `GroupInvitation`, `AuditLog`, `GroupMessage`)
  - `services.py` — `@transaction.atomic` financial & governance business logic (`select_for_update()`, idempotency, balance checks, notifications, `AuditLog`)
  - `mfa.py` — Zero-dependency RFC 6238 HMAC-SHA1 TOTP secret generation & replay-protected verification
  - `security.py` — Atomic cache-backed `@rate_limit_post` decorator and proxy-safe `get_client_ip`
  - `permissions.py` — DRF `IsVerifiedAuthenticated` & `FinancialRateThrottle`
  - `forms.py` — Django server-side validation forms (`RegistrationForm`, `LoginForm`, `MfaCodeForm`, `CreateGroupForm`, `DepositForm`, `PaymentRequestForm`, `InternalTransferForm`, `RecurringPaymentForm`, etc.)
  - `views.py` — SSR HTML views, CSV/PDF exports (`reportlab`), error handlers, `/api/health/`
  - `api_views.py` & `serializers.py` — DRF JSON API endpoints and serializers
  - `tasks.py` & `management/commands/` — Celery Beat tasks, `process_recurring_payments`, `ensure_default_admin`, `seed_demo_data`
  - `migrations/` — Schema & safe data migrations (`0001` through `0011`)
- `templates/` — `base.html`, `layouts/app_shell.html`, `partials/`, `core/*.html`, `403.html`, `404.html`, `500.html`
- `static/` — `css/styles.css`, `js/app.js`, `img/`

---

## 2. Engineering Conventions
1. **Financial Mutations:** All balance changes MUST execute inside `core/services.py` under `@transaction.atomic` and `GroupWallet.objects.select_for_update()`. Multi-wallet locks (`execute_internal_transfer`) lock rows in ascending UUID order to avoid PostgreSQL deadlocks.
2. **Idempotency Keys:** Financial mutations validate idempotency keys **after** acquiring row locks, handling duplicates via `DuplicateTransactionError`.
3. **Authorization First:** Never rely solely on client-side checks or UI visibility. Views and services verify `_assert_active_contributor(...)` / `platform_admin_required` / `IsVerifiedAuthenticated`.
4. **UUID Parsing:** Always use `_get_object_or_404_uuid(...)` or `_parse_uuid(...)` when parsing user-supplied UUID IDs in web views so invalid strings return clean `404`/`400` responses instead of `500 ValidationError`.
5. **CSV & XSS Safety:** Pass exported text cells through `_csv_safe_cell(...)` to neutralize spreadsheet formulas (`=`, `+`, `-`, `@`, `\t`, `\r`). Use Django template auto-escaping and `textContent` in DOM JS.

---

## 3. Useful Management Commands
```powershell
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py process_recurring_payments
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
```
