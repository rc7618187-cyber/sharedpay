# SharePay — Security Guide (`SECURITY_GUIDE.md`)

> [!IMPORTANT]
> **Demo Money Policy:** SharePay runs exclusively in simulated-money mode (`DEMO_MONEY_ONLY=True`, `REAL_MONEY_PAYMENTS_ENABLED=False`). Startup raises `ImproperlyConfigured` if `REAL_MONEY_PAYMENTS_ENABLED=True` is set.

---

## 1. Authentication, Password & 2FA Security
- **Password Storage:** `PBKDF2PasswordHasher` primary with `ScryptPasswordHasher` fallback and all 4 Django password strength validators (`config/settings.py`).
- **Two-Factor Authentication (RFC 6238 TOTP):** Implemented in `core/mfa.py` (`HMAC-SHA1`, 30s intervals, `±1` step drift window, constant-time `hmac.compare_digest`). Enabling 2FA in `/profile/` generates a Base32 secret (`User.mfa_secret`); password sign-in cycles the session key, requires `/login/2fa/` verification (`max 5 attempts`, 5-minute TTL, `@rate_limit_post`), and records redeemed time-steps in cache to block single-window code replay.
- **Session & Cookie Security:** `SESSION_COOKIE_HTTPONLY=True`, `CSRF_COOKIE_HTTPONLY=True`, `SameSite=Lax`, `X_FRAME_OPTIONS='DENY'`, and strict host-checked open-redirect validation (`url_has_allowed_host_and_scheme`).

---

## 2. Authorization & Ledger Integrity
- **Group Isolation & RBAC:** Every group page, wallet, contribution, payment, internal transfer, chat thread, and report enforces `_assert_active_contributor(...)`. Removed (`SUSPENDED`) users cannot self-rejoin via invitation codes or stale invite links.
- **Platform Admin Separation:** `/admin-portal/` and cross-user profile overrides enforce `platform_admin_required` (`PLATFORM_ADMIN` / `SUPER_ADMIN` / `is_staff` / `is_superuser`).
- **PostgreSQL Locking & Idempotency:** Single-wallet operations acquire `GroupWallet.objects.select_for_update()` before idempotency checks; `execute_internal_transfer` locks source and destination wallets in sorted UUID order to prevent deadlocks. Settled `Transaction` rows and `AuditLog` entries are immutable (`save()`/`delete()` blocked in models and `AuditLogAdmin`).

---

## 3. Input, Upload & Export Protections
- **Rate Limiting:** `@rate_limit_post` (`core/security.py`) throttles auth, MFA, financial mutations, CSV/PDF exports, and group chat using atomic `cache.add`/`cache.incr` (use `REDIS_URL` for shared cache across multi-worker deployments) and `TRUSTED_PROXY_COUNT` proxy IP extraction.
- **Avatar Uploads:** Strictly allows `PNG`, `JPEG`, `WEBP` via Pillow (`<= 2 MB`, `<= 4096×4096 px`) with randomized UUID filenames.
- **CSV Formula Injection Protection:** Export cells beginning with `=`, `+`, `-`, `@`, `\t`, or `\r` are prefixed with `'`.
