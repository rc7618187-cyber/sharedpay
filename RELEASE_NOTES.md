# SharePay — Release Notes (`RELEASE_NOTES.md`)

---

## Current Release — Enterprise Remediation & Feature Completion (`2026-12-28`)

### Added
- **RFC 6238 TOTP Two-Factor Authentication (`core/mfa.py`, `/login/2fa/`, `/profile/`):** Authenticator enrollment key, scannable inline SVG QR code (`qrcode`), `otpauth://` provisioning URI, verification & secret rotation controls, and replay-protected 6-digit login challenge with attempt cap and rate limiting.
- **CSP Security Headers (`core/middleware.py`):** Per-request cryptographic script nonces (`Content-Security-Policy`) and `Permissions-Policy`, with inline event handlers replaced by `data-auto-submit="true"` in `static/js/app.js`.
- **Fair-Share Expense Split & Settle-Up Plan (`/analytics/`, `/api/groups/<id>/analytics/`):** Computes equal member expense share, individual ahead/even/owes split balance, and greedy minimal-transfer Who-Owes-Whom settle-up suggestions.
- **Per-Transaction PDF Receipts (`/transactions/<uuid:tx_id>/receipt/`):** Authorized group members can download branded ReportLab PDF receipts directly from the transaction detail modal.
- **Cloud Cache & Storage Readiness (`requirements.txt`, `requirements-cloud.txt`, `config/settings.py`):** Pinned `redis`, `packaging`, and `qrcode` in `requirements.txt`, wired `REDIS_URL`/`KV_URL`/`UPSTASH_REDIS_URL` cache and optional S3/R2 `django-storages` (`AWS_STORAGE_BUCKET_NAME`).
- **Simulated Internal Transfers (`/transfers/`, `/api/transfers/`):** Atomic wallet-to-wallet simulated demo transfers between active same-currency SharePay groups using deterministic UUID row locking, mandatory reason selection, receiver invitation code / email targeting, and paired `TRANSFER_OUT` / `TRANSFER_IN` ledger entries.
- **Pending ACH Settlement Action (`/contributions/`, `/api/contributions/<id>/decision/` `CLEAR_ACH`):** Authorized Group Owners and Admins can atomically settle pending Bank ACH contributions from `pending_balance` to `available_balance`.
- **Member Group Communication (`/chat/`, `/api/groups/<id>/chat/`):** Group-isolated message board with XSS-safe rendering and rate limiting.
- **Non-Vercel Worker Dependency Blueprint (`requirements-worker.txt`):** Explicit `redis` + `packaging` dependency pinning for Docker/Render Celery workers and optional `REDIS_URL` distributed cache in `config/settings.py`.
- **Phase 13 Documentation Suite:** `INSTALLATION_GUIDE.md`, `DEVELOPER_GUIDE.md`, `DATABASE_DOCUMENTATION.md`, `API_DOCUMENTATION.md`, `TESTING_GUIDE.md`, `SECURITY_GUIDE.md`, `TROUBLESHOOTING.md`, and `RELEASE_NOTES.md`.

### Changed & Fixed
- **Strict Group Capacity (`2–10` Members):** Updated `Group.max_members` default (`10`), `CheckConstraint` (`chk_group_max_members_2_to_10`), forms, services, templates, APIs, and safe migration `0011` data clamping.
- **Direct Registration Flow (`51bd14b`):** New signups activate immediately and log directly into `/dashboard/`.
- **Error Handling & Select UI (`e2c11c8`):** Standardized `_get_object_or_404_uuid` returning HTTP `404` on malformed POST UUIDs (`BUG-11`) and fixed duplicate `<select>` dropdown chevrons (`BUG-20`).
- **Audit Security & Performance Remediations (`BUG-01`–`BUG-19`):** Fixed suspended member rejoin, cross-group recurring triggers, fail-open `SECRET_KEY`, idempotency lock ordering, reversed payment spend caps, CSV formula escaping, `/api/health/` output sanitization, `AuditLogAdmin` immutability, strict avatar uploads, N+1 spending query aggregation, and mobile accessibility.
