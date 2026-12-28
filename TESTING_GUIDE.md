# SharePay — Testing Guide (`TESTING_GUIDE.md`)

---

## 1. Automated Django Test Suite
Tests run against PostgreSQL (`core/tests.py`) covering Models, Auth/MFA, Profiles, Group RBAC (`2–10` cap), Shared Wallet Concurrency, Contributions & ACH Clearing, Payment Rules & Limits, Ledger Reversals, Internal Transfers, Admin Controls, Recurring Schedules, Notifications, Analytics, Group Chat, N+1 Query Budgets, and Security Edge Cases.

```powershell
# Pre-test checks
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py check

# Full test suite
.\.venv\Scripts\python.exe manage.py test core --verbosity=2

# Fast targeted run for recent security & feature work
.\.venv\Scripts\python.exe manage.py test core.tests.FeatureBacklogVerificationTests core.tests.AuditPhase2P0RegressionTests core.tests.AuditPhase2P1RegressionTests core.tests.AuditPhase3ChatAndPerformanceTests --verbosity=2
```

---

## 2. CI/CD Pipeline Checks (`.github/workflows/ci-cd.yml`)
Every push/PR to `main` runs against `postgres:17-alpine` + `redis:7-alpine`:
1. `python manage.py makemigrations --check --dry-run`
2. `python manage.py check && python manage.py check --deploy`
3. `python manage.py migrate --noinput`
4. `python manage.py collectstatic --noinput`
5. `python manage.py test core --verbosity=2`
6. Docker container image build verification (`Dockerfile`)

---

## 3. Manual & Browser Verification Checklist
1. **Auth & MFA:** Verify `/register/` direct signup -> `/dashboard/`, enable 2FA in `/profile/`, test `/login/` -> `/login/2fa/` challenge & replay block.
2. **Capacity & RBAC:** Verify Create Group rejects `> 10` members, outsiders get `403`, and `SUSPENDED` members cannot rejoin via code.
3. **Wallet, ACH & Transfers:** Verify instant vs `ACH` deposits, owner `"Settle Pending ACH"`, and `/transfers/` updating sender & receiver balances atomically.
4. **Responsive Layout:** Verify desktop (`1440×900`) and mobile (`390×844`) layouts for zero horizontal overflow, clean `<select>` chevrons, and `0` console errors.
