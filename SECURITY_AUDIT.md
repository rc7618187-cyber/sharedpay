# SharePay — Defensive Security Audit (`SECURITY_AUDIT.md`)

**Scope:** Non-destructive defensive review aligned to OWASP Web Application Security Verification principles across `config/`, `core/`, `templates/`, `static/`, and deployment workflows.  
**Note:** No `.env` secrets, API keys, or credentials are disclosed.

---

## 1. Security Controls Verified & Hardened

| Control Area | Implementation Verified | Phase 2+ Hardening Applied |
|---|---|---|
| **Password Storage & Complexity** | `PBKDF2PasswordHasher` primary + `ScryptPasswordHasher`; all 4 Django `AUTH_PASSWORD_VALIDATORS` (`config/settings.py:172-215`). | Confirmed intact across all auth flows. |
| **Session & Cookie Protection** | `HttpOnly` + `SameSite=Lax` on session & CSRF cookies; `SECURE_PROXY_SSL_HEADER`; configurable `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `HSTS`. | Fail-closed `SECRET_KEY` check added when `DEBUG=False` (`config/settings.py:55-58`). |
| **CSRF & XSS Protections** | `CsrfViewMiddleware` enabled; all HTML POST forms carry `{% csrf_token %}`; templates rely on Django autoescaping; group chat JS uses `textContent` (no `innerHTML` on user text). | Fixed CSV formula injection (`= + - @ \t \r`) on server & client exports (`core/views.py`, `static/js/app.js`). |
| **Broken Access Control / RBAC** | Server-side checks on every view & service (`@verified_login_required`, `@platform_admin_required`, `_assert_active_contributor`); group-isolated ledger and wallet summaries. | Closed 20 DRF `IsVerifiedAuthenticated` bypasses (`core/api_views.py`); blocked `SUSPENDED` self-rejoin (`core/services.py`); scoped manual recurring run to authorized `group_id` (`core/views.py`, `core/tasks.py`); hid admin nav links from non-admins. |
| **Email & Account Verification** | Verified email required before dashboard/API access; 24-hour signed tokens (`core/tokens.py`). | Re-verification enforced when a user updates their own email (`core/views.py:2195-2219`). |
| **Financial & Concurrency Safety** | `@transaction.atomic`, `select_for_update()`, `CheckConstraint` non-negative wallet balances, `idempotency_key` unique constraints, `DEMO_MONEY_ONLY` compliance guard. | Moved idempotency lookup after wallet lock; enforced non-empty matching reversal keys; fixed reversed payment spend headroom; blocked deposits on non-active groups. |
| **File Upload Security** | `2 MB` size limit on profile pictures. | Added Pillow image verification (`PNG`/`JPEG`/`WEBP` allowlist), `4096×4096` dimension cap, UUID filename randomization (`core/forms.py`). |
| **Audit Logging Integrity** | Append-only `AuditLog` (`BigAutoField`, blocks instance `save()`/`delete()`). | Locked down `AuditLogAdmin` (`has_add/change/delete_permission = False`, removed bulk `delete_selected`). |
| **Endpoint & Deployment Hygiene** | Branded `403.html`, `404.html`, `500.html`; constant-time `hmac.compare_digest` on Vercel Cron `CRON_SECRET`. | Stripped `database_engine`/`database_name`/raw error strings from public `/api/health/`; hardened CI with `check --deploy` and removed `|| true` backup bypass in `scripts/deploy.sh`. |

---

## 2. Explicit Scope Limitations & Remaining Security Recommendations

What was **checked**: static code inspection of all Python, HTML, JS, CSS, and deployment configs; Django test suite (`46` passing tests) including negative RBAC, CSRF, idempotency, malformed input, and concurrent execution checks; live local browser verification; dependency consistency check (`pip check`).

What was **not checked / requires specialist or external review**:
1. Automated CVE scanning (`pip-audit` / `safety`) against live vulnerability databases in an external scanner.
2. Penetration testing against the live Vercel production endpoint (prohibited/out-of-scope during audit).
3. Formal accessibility/WCAG automated audit (`axe-core` / Lighthouse CLI).

### Remaining Open Security Recommendations (Accepted Risk / Infrastructure Backlog)
1. **Distributed Rate Limiting Cache:** `config/settings.py` now supports `REDIS_URL` (`django.core.cache.backends.redis.RedisCache`) when configured, falling back to `LocMemCache` when unset; attach Upstash Redis / Vercel KV on Vercel serverless for global cross-instance brute-force enforcement.
2. **Real MFA Challenge on Login (Implemented):** `User.mfa_enabled` now enforces an RFC 6238 6-digit TOTP challenge (`/login/2fa/` via `core/mfa.py`) with 5-attempt lockout, rate limiting, and single-window anti-replay protection whenever `mfa_secret` is enrolled.
3. **Production Default Admin Policy:** Disable or clear `ensure_default_admin` fallback credentials (`DEFAULT_ADMIN_PASSWORD`) via explicit production env config once the initial admin password has been changed in production.
4. **Strict `ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` & CSP Header:** Narrow `.vercel.app` wildcard to exact production hostname(s) and add a strict `Content-Security-Policy` after moving remaining inline scripts/styles into `static/`.
5. **Credential Hygiene:** Ensure rotated Neon DB and production Admin passwords remain updated in Vercel Environment Variables only (never committed).
