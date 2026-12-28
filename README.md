# SharePay

**Share Money. Manage Together.**

SharePay is a full-stack Group Shared Account Management web application built with **Django**, **Django REST Framework**, **PostgreSQL**, **Celery & Celery Beat**, **Bootstrap 5**, and **Chart.js**. Trusted groups can create shared demo wallets, manage member roles, approve contributions and outbound expenses, enforce multi-level spending caps, schedule recurring payments, and monitor analytics with immutable financial audit trails.

> **Demo Money Policy:** SharePay runs exclusively in **Demo Money Only** mode (`DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False`). No real-money transfers are initiated until all required legal and regulatory arrangements are completed.

## Key Capabilities

- **Authentication & Security:** Verified email activation, PBKDF2-SHA256 / Scrypt password hashing, password reset, CSRF protection, rate limiting, and append-only `AuditLog`.
- **Group Management & RBAC:** Create groups (`10–20` members), share unique invite codes/links, assign one Group Administrator, and enforce `Owner`, `Admin`, `Member`, and read-only `Viewer` permissions.
- **Shared Demo Wallet & Ledger:** ACID row-locked (`select_for_update()`) balance buckets (`available`, `pending`, `reserved`) with non-negative DB constraints and idempotency keys.
- **Contributions & Payments:** Optional contribution approval toggle, required payment reasons (`House rent`, `Electricity`, `Water`, `Groceries`, `Internet`, `Food`, `Other expenses`), and approval-gated payment settlement.
- **Group Admin Controls:** Individual member spending caps, daily/weekly/monthly group payout limits, member payment enable/disable toggles, and group wallet freeze/unfreeze.
- **Recurring Demo Payments:** Weekly, monthly, quarterly, and custom-day schedules via Celery & Celery Beat (`config/celery.py`) with per-occurrence duplicate prevention.
- **Notifications & Analytics:** In-app Notification Center with unread badges, group announcements, Chart.js analytics dashboard, and CSV/PDF reports.

## Local Quick Start

```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py test core --verbosity=2
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

See [DEPLOYMENT.md](DEPLOYMENT.md) for production deployment, HTTPS, PostgreSQL backups, Nginx, Docker Compose, logging, and CI/CD (`.github/workflows/ci-cd.yml`) setup.
