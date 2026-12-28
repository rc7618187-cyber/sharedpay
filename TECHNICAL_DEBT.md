# SharePay — Technical Debt Inventory (`TECHNICAL_DEBT.md`)

**Generated:** 2026-12-28 (Phase 1 Audit Baseline)

---

## 1. Dead, Unused, Duplicate & Unimplemented Code

| Category | Location | Details |
|---|---|---|
| **Unused DRF Throttle** | `core/permissions.py:25-28`, `config/settings.py:272` | `AuthRateThrottle` (`10/min`) defined and configured, never attached to any view. |
| **Unused Celery Task** | `core/tasks.py:12-19` | `execute_single_recurring_payment_task` is never called anywhere. |
| **Unused JS Helpers** | `static/js/app.js:56-64, 75-104` | `SharePay.formatCurrency` and `SharePay.exportTableToCSV` are never invoked in any template. |
| **Unused Template Context** | `core/views.py:668-675, 725`; `core/context_processors.py:14` | `goal_percent` calculated for `group_dashboard.html` but never displayed; `recent_unread_notifications` queried on every authenticated request but unused in `app_shell.html`. |
| **Duplicate IP Helper** | `core/views.py:104-108` vs `core/security.py:9-13` | `_get_client_ip` duplicates `get_client_ip` in `core/security.py` despite `views.py:31` importing `.security`. |
| **Duplicate URL Route** | `core/urls.py:25` vs `core/urls.py:34` | `wallet/export/` and `transactions/export/` both point to `views.export_transactions_csv`. |
| **Duplicate UI Workflows** | `shared_wallet.html` vs `contributions.html`; `app_shell.html` desktop vs mobile nav; approval queues in 3 templates | Deposit form duplicated across two pages; mobile offcanvas nav duplicates desktop nav with drifting links/badges; payment approval queue markup copied 3 times. |
| **Unimplemented Enum Paths** | `core/models.py:115, 343, 574, 744` | `Group.Status.PENDING_APPROVAL`, `TransactionType.INTERNAL`, `PaymentRequest.Status.PENDING_PLATFORM_REVIEW`, and `RecurringPayment.Direction.CONTRIBUTION` lack active creation/processing paths. |
| **Unregistered Admin Model** | `core/admin.py` | `RecurringPaymentExecution` is missing from Django Admin registrations. |
| **Stranded Root Artifacts** | `package-lock.json`, `logs/sharedvault.log`, `api/wsgi.py` | Empty `package-lock.json` (`"packages": {}`) with no `package.json`; stale `sharedvault.log` log artifact; `api/wsgi.py` superseded by Vercel native Django routing (`WSGI_APPLICATION`). |

---

## 2. Database & Query Performance Debt

1. **N+1 Queries in Ledger & Dashboards:**
   - `core/views.py:1587`: `Transaction.objects.filter(reversed_transaction=tx).exists()` runs inside the per-row pagination loop (up to 25 extra queries per page).
   - `core/services.py:1549-1568` (`get_group_member_spending`): executes 5 `PaymentRequest` aggregate queries per active member in a loop (up to 100 queries for a 20-member group).
   - `core/serializers.py:73-81` (`GroupSerializer.get_my_role`): queries `obj.memberships.filter(...)` per `Group` without `prefetch_related`.
   - `core/context_processors.py:11-15`: executes 2 notification queries on every authenticated HTML response (`user_dashboard` runs a 3rd redundant notification query at `views.py:512`).
2. **Serverless Connection Pooling (`config/settings.py:148, 162`):** `CONN_MAX_AGE=60` on Vercel serverless lambdas without PgBouncer optimization risks exhausting PostgreSQL connection slots under concurrency.
3. **Naïve Cross-Currency Aggregation (`core/views.py:487-497, 2059`):** Summing `available_balance` and `amount` across groups assumes homogeneous currency (`USD`) and prepends `$` in UI.

---

## 3. Frontend & CSS/JS Technical Debt

1. **Broken `.needs-validation` + `novalidate` Pattern (`16+` forms):** Forms disable browser HTML5 validation via `novalidate` while `static/js/app.js` contains no submit validation handler, leaving Bootstrap `.invalid-feedback` blocks unreachable and causing modal/wallet forms (`shared_wallet.html`, `contributions.html`, `#createGroupModal`, `#joinGroupModal`, `#inviteMemberModal`, `#editRulesModal`, `group_admin_controls.html`) to reload silently on bad input.
2. **Non-existent Bootstrap Classes:** `home.html:29` (`py-lg-6`) and `analytics.html:33` (`w-md-auto`) do not exist in Bootstrap 5.3.3.
3. **Legacy Branding Identifiers:** `SV-` invite prefix (`core/models.py:15`, `user_dashboard.html:262`), `sv_` auto-usernames (`core/forms.py:55`), and `sv-*` CSS classes mixed with `sp-*` classes (`styles.css`, `app.js`).
4. **7 Inline `<script>` Blocks & 20+ Inline `style="..."` Attributes:** Complicates CSP (`Content-Security-Policy`) enforcement and asset caching.
5. **Missing CDN SRI & Fallback:** Bootstrap Icons (`templates/base.html:24-27`) and Chart.js (`templates/core/analytics.html:253`) lack `integrity`/`crossorigin` attributes and offline/error fallbacks.
6. **Hardcoded `$` Currency Signs:** `payment.html:230-239`, `recurring_payments.html:72`, `user_dashboard.html:15,27`, and `admin_dashboard.html:13` ignore non-USD group currencies (`EUR`, `GBP`, `INR`).

---

## 4. Infrastructure, Dependencies & Documentation Debt

1. **Python Version Drift:** `.python-version` (`3.12`) vs `Dockerfile` (`python:3.14-slim`) vs `.github/workflows/ci-cd.yml` (`3.14`).
2. **Missing `redis` Dependency (`requirements.txt`):** Referenced in `docker-compose.yml`, `render.yaml`, `DEPLOYMENT.md`, and `ci-cd.yml`, absent from `requirements.txt`.
3. **Dev/Prod Dependency Coupling (`requirements.txt`):** 29 mixed direct/transitive pins include Celery/Gunicorn/Waitress in Vercel's serverless build; no `requirements-dev.txt` or automated vulnerability audit (`pip-audit`).
4. **Incomplete CI Checks (`.github/workflows/ci-cd.yml`):** Missing `python manage.py check --deploy`, linter/formatter (`ruff`), security audit (`bandit` / `pip-audit`), and browser/Playwright E2E tests.
5. **Deployment Script Fragility (`scripts/deploy.sh`):** Ignores backup errors (`|| true` at line 11) and lacks automated rollback upon failed migration or health check.
6. **Outdated Counts in Docs:** `DEPLOYMENT.md:137` and `.github/workflows/ci-cd.yml:90` report `35 tests` instead of the current `37` tests.
7. **Placeholder Test Coverage Gaps:** Zero browser E2E tests, zero accessibility tests, zero query-count tests, and incomplete concurrency tests for membership capacity, approvals, reversals, and recurring executions.
