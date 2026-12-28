# SharePay — Prioritized Remediation Plan (`REMEDIATION_PLAN.md`)

**Generated:** 2026-12-28 (Phase 1 Output — Awaiting Approval Before Code Changes)

---

## 1. Safety, Backup & Rollback Strategy (Mandatory Before Execution)

1. **Environment Isolation:** All Phase 2–14 code fixes, database migrations, Playwright tests, and load tests must execute strictly in an isolated local/staging PostgreSQL database — **never** against production Neon data without explicit user sign-off.
2. **Pre-Migration Backup:** Before any production migration is approved, take a verified logical snapshot (`pg_dump` / Neon branch point) and confirm `pg_restore` / Neon branch restore steps.
3. **Git Branching:** Perform remediations on a dedicated feature/audit branch (e.g., `audit/remediation-phase2`) with clean, per-issue commits, tests written/updated alongside each fix, and no auto-deploy until final review.

---

## 2. Decisions Required From Project Owner Before Phase 2

Please confirm your decision on these **4 scope / policy questions** before any code edits start:

1. **Maximum Group Member Limit (Spec = `10` vs. Current Code = `10–20`):**
   - Should we tighten `Group.max_members` and `CreateGroupForm` to enforce **maximum 10 members** (`1 <= max_members <= 10` or fixed `10`, plus `2–10` range) to match the stated requirement, or keep `10–20` configurable?
2. **Member Communication / Chat (Currently Missing):**
   - Should we implement a dedicated **Group Chat / Message Thread** (DB-backed `GroupMessage` model + SSR/polling UI inside `/group/` or `/chat/` + DRF API, mobile-friendly and rate-limited — works on Vercel serverless without external WebSocket servers), since Vercel serverless cannot maintain persistent WebSockets without external services?
3. **Simulated Transfers vs. Outbound Payments:**
   - Right now `payment.html` handles **group → external recipient** payments (`House rent`, `Electricity`, etc.). Do you also want **wallet-to-wallet / member-to-member internal simulated transfers** inside SharePay, or are outbound group payments + member deposits the full intended scope?
4. **Default Admin Seeding & Multi-Target Files:**
   - Should `ensure_default_admin` remain automatic in `scripts/vercel_build.sh` (with a recommendation to gate it behind an env flag or warn on default credentials), and should non-Vercel files (`Dockerfile`, `docker-compose.yml`, `render.yaml`, `Procfile`, empty `package-lock.json`) be maintained cleanly alongside Vercel or stripped back?

---

## 3. Prioritized Execution Roadmap

### Priority 0 (P0) — Critical Security & Data-Integrity Fixes
| ID | Issue & Location | Planned Fix & Regression Test |
|---|---|---|
| **P0-1** | Removed (`SUSPENDED`) users can re-join via invite code (`core/services.py:1123-1127, 1339-1342`) | Block reactivation of `SUSPENDED` memberships in `join_group_by_code` and `accept_group_invitation` (require explicit admin re-invite/un-suspend); add negative regression tests. |
| **P0-2** | 20 DRF endpoints use `IsAuthenticated` instead of `IsVerifiedAuthenticated` (`core/api_views.py`) | Replace `@permission_classes([permissions.IsAuthenticated])` with `IsVerifiedAuthenticated` across all workspace/financial/admin endpoints; add unverified-user 403 API tests. |
| **P0-3** | Manual `"Run Due"` button executes schedules across all groups (`core/views.py:1309-1327`) | Pass `group_id=str(group.id)` to `process_due_recurring_payments_task.delay(...)` and scope `process_due_recurring_payments` cleanly; add cross-group isolation test. |
| **P0-4** | `SECRET_KEY` fallback & `DEBUG=True` fail-open (`config/settings.py:50-56`) | Require `SECRET_KEY` (`ImproperlyConfigured` when `DEBUG=False` and key is missing/insecure); add startup check test. *(Keep `DEBUG` dev-friendly locally only when explicitly configured.)* |
| **P0-5** | Profile email update skips re-verification (`core/views.py:2146-2155`) | On email change by self, reset `is_email_verified=False` (or verify token first via pending email flow) and send verification link; add regression test. |
| **P0-6** | Pre-lock `idempotency_key` race & `reverse_settled_transaction` empty/mismatched key bug (`core/services.py:103, 646, 1727`) | Move idempotency lookup after `select_for_update()`, catch concurrent `IntegrityError` cleanly as `DuplicateTransactionError`, enforce non-empty key and matching `reversed_transaction_id`; add threaded concurrency tests. |

### Priority 1 (P1) — High Security, Access Control & Business Logic Fixes
| ID | Issue & Location | Planned Fix & Regression Test |
|---|---|---|
| **P1-1** | Shared rate limiting & spoofable `X-Forwarded-For` (`core/security.py`, `config/settings.py:249`) | Add database-backed or Redis-optional shared cache support for rate limits (atomic `incr` / `add`), add `@rate_limit_post` to `resend_verification_view`, `reset_password_view`, and ledger reversals, attach `FinancialRateThrottle` to contribution/admin DRF views, and configure trusted proxy IP parsing (`NUM_PROXIES` / rightmost untrusted hop). |
| **P1-2** | CSV formula injection & `health_check` info disclosure (`core/views.py:1647, 1828, 2277`, `app.js:75`) | Prefix cells starting with `= + - @ \t \r` with `'` in all CSV exports; restrict public `/api/health/` to `status`, `service`, `database_status`, and `demo_money_only` (omit engine/name/raw exception). |
| **P1-3** | Reversed settled `PaymentRequest` still counts against spending caps (`core/services.py:461-512`) | Exclude payments whose `settlement_transaction` has a `reversal_entry` when calculating daily/weekly/monthly/individual spend; add test. |
| **P1-4** | `approve_payment_request` ignores `required_admin_approvals`; `api_views.py` `"false"` bool coercion (`services.py`, `api_views.py:636`) | Implement strict bool parser for API inputs, validate `required_admin_approvals >= 1`, validate `CurrencyChoices`, enforce `group.status == ACTIVE` on `deposit_to_group_wallet` & `invite_member_to_group`. *(Confirm multi-admin approval model vs single active admin constraint.)* |
| **P1-5** | `execute_recurring_payment` advances `next_run_date` on failure & `create_recurring_payment` misses `_parse_decimal` (`services.py:1868, 2096`) | Use `_parse_decimal` for validation; preserve/retry `next_run_date` cleanly on failure without falsely marking schedule `COMPLETED`; add regression test. |
| **P1-6** | Non-UUID query/POST IDs raise `ValidationError` (500); GET mutates state on `/invite/<token>/` | Add UUID validation helper returning clean `400`/`404` + message; render invite confirmation page with POST acceptance on `/invite/<token>/`. |
| **P1-7** | Upload validation & `AuditLogAdmin` bulk deletion (`core/forms.py:178`, `core/admin.py:107`) | Enforce strict image extension/format allowlist (`PNG`, `JPEG`, `WEBP`), dimension bounds, UUID filenames, and disable `has_add_permission` / `has_delete_permission` / bulk delete action in `AuditLogAdmin`. |
| **P1-8** | Target requirement features (pending Phase 2 decision): Member Limit `10`, Group Chat, Internal Transfers | Implement approved scope with DB constraints, services, API endpoints, templates, and tests. |

### Priority 2 (P2) — Frontend Validation, Multi-Currency, Responsive & Accessibility Fixes
| ID | Issue & Location | Planned Fix |
|---|---|---|
| **P2-1** | Silent modal/wallet form failures & broken `.needs-validation` (`app.js`, 6 templates) | Wire Bootstrap `.needs-validation` handler in `app.js`, add server `else:` form error feedback + auto-reopen failing modals (`#createGroupModal`, `#joinGroupModal`, `#inviteMemberModal`, `#editRulesModal`), render `non_field_errors` & field values cleanly, include `partials/messages.html` in `reset_password.html`. |
| **P2-2** | `#spLoadingOverlay` freeze on password mismatch & bfcache (`app.js:148-160`, `register.html`) | Fix validation order + add `pageshow` `hideLoading()` reset. |
| **P2-3** | Role-gated sidebar links (`app_shell.html:24, 71`), icon spacing (`line 60`), `$` currency hardcoding | Hide `Group Admin Controls` & `Admin Dashboard` links when user lacks role; unify desktop/mobile nav; fix notification flex spacing; format currency dynamically using group/user currency; fix mixed-currency totals. |
| **P2-4** | Accessibility & CSS (`styles.css`, templates) | Add `<label for>`/`id` & `aria-label` across selects/inputs/mobile icon buttons/tabs/charts/progress bars; add visible `:focus-visible` focus rings on `.btn-sv-*`; improve low-contrast `text-white-50` & `.sv-nav-label`; remove invalid `py-lg-6` / `w-md-auto`; add CDN SRI hashes & Chart.js fallback message. |

### Priority 3 (P3) — Performance, Concurrency & E2E Testing
| ID | Area | Planned Work |
|---|---|---|
| **P3-1** | N+1 Query Elimination | Annotate/select `reversal_entry` in `transaction_history`; aggregate `get_group_member_spending` in bulk (`values('requested_by').annotate(...)`); prefetch `memberships` in `api_groups`; drop unused `recent_unread_notifications` query. Add `assertNumQueries` tests. |
| **P3-2** | Expanded Concurrency & Security Suite | Add multi-threaded `TransactionTestCase` coverage for max-member capacity races, double approval/rejection races, reversal races, admin reassignment races, and recurring execution races. |
| **P3-3** | Browser E2E & Accessibility Suite | Run Playwright/browser tests across desktop (`1440×900`), tablet (`768×1024`), and mobile (`390×844`) viewports checking console errors, responsiveness, forms, and charts. |

### Priority 4 (P4) — DevOps, CI/CD & Documentation Updates
| ID | Area | Planned Work |
|---|---|---|
| **P4-1** | Dependencies & CI/CD Hardening | Add `redis` to `requirements.txt` (or split `requirements-server.txt`), align Python `3.12`/`3.14` across `.python-version`, `Dockerfile`, and `ci-cd.yml`, add `check --deploy`, `ruff`, `pip-audit`, and remove empty `package-lock.json`. |
| **P4-2** | Logging, Media & Deploy Safety | Fix shared log file contention in `docker-compose.yml`, document serverless `/tmp/sharepay_media` + S3/Vercel Blob upgrade path, remove `|| true` silent backup failure in `scripts/deploy.sh`, add Neon/Vercel backup/restore runbook. |
| **P4-3** | Full Documentation Suite (Phase 13–14) | Author/update `README.md`, `INSTALLATION_GUIDE.md`, `DEVELOPER_GUIDE.md`, `DATABASE_DOCUMENTATION.md`, `API_DOCUMENTATION.md`, `TESTING_GUIDE.md`, `SECURITY_GUIDE.md`, `DEPLOYMENT_GUIDE.md`, `TROUBLESHOOTING.md`, `RELEASE_NOTES.md`, and final audit/test reports after verification. |
