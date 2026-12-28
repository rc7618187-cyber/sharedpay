# SharePay — API Documentation (`API_DOCUMENTATION.md`)

**Base Path:** `/api/`  
**Authentication:** Django `SessionAuthentication` (CSRF-protected for authenticated mutations)  
**Default Permission:** `core.permissions.IsVerifiedAuthenticated` (active authenticated user; unauthenticated requests return HTTP `403`)  
**Financial Throttling:** `core.permissions.FinancialRateThrottle` (`40/min` user throttle)

---

## 1. Public & Scheduled Operations

| Method | Endpoint | Permission | Description |
|---|---|---|---|
| `GET` | `/api/health/` | `AllowAny` | Returns JSON service & DB health (`service`, `framework`, `database_status`, `demo_money_only`, `real_money_payments_enabled`) without leaking internal DB details. |
| `GET`/`POST` | `/api/cron/process-recurring/` | `AllowAny` + `Authorization: Bearer <CRON_SECRET>` | Runs due recurring payments & upcoming reminders for Vercel Cron Jobs (`hmac.compare_digest` check; returns `403` if secret invalid/missing). |

---

## 2. Groups & Membership

| Method | Endpoint | Roles | Description |
|---|---|---|---|
| `GET` | `/api/groups/` | Active Member | List active groups the authenticated user belongs to. |
| `POST` | `/api/groups/` | Authenticated | Create a new group (`max_members` `2–10`, default `10`) + wallet + spending limit. |
| `POST` | `/api/groups/join/` | Authenticated | Join an active group using `invitation_code` (blocks `SUSPENDED` self-rejoin & enforces `<= 10` capacity). |
| `POST` | `/api/groups/<uuid:group_id>/regenerate-code/` | `OWNER`, `ADMIN` | Generate a new invitation code. |
| `POST` | `/api/groups/<uuid:group_id>/invitations/<uuid:invitation_id>/revoke/` | `OWNER`, `ADMIN` | Revoke a pending group invitation link cleanly. |
| `POST` | `/api/groups/<uuid:group_id>/members/<uuid:membership_id>/role/` | `OWNER`, `ADMIN` | Update member role (`MEMBER`, `ADMIN`, `VIEWER`). |
| `POST` | `/api/groups/<uuid:group_id>/members/<uuid:membership_id>/remove/` | `OWNER`, `ADMIN` | Suspend/remove a member cleanly. |

---

## 3. Shared Wallet, Contributions, Transfers & Payments

| Method | Endpoint | Roles / Notes |
|---|---|---|
| `GET` | `/api/groups/<uuid:group_id>/wallet/` | Backend wallet balances (`available`, `pending`, `reserved`) and summary totals. |
| `POST` | `/api/groups/<uuid:group_id>/deposit/` | Idempotent demo deposit (`CARD`, `ACH`, `WIRE`, `UPI`; `ACH` credits `pending_balance`). |
| `GET`/`POST` | `/api/groups/<uuid:group_id>/contributions/` | List contribution history (`?status=`) or submit a contribution request. |
| `POST` | `/api/contributions/<uuid:contribution_id>/decision/` | `OWNER`/`ADMIN`: `decision` = `APPROVE`, `REJECT`, or `CLEAR_ACH` (settles pending ACH balance). |
| `POST` | `/api/groups/<uuid:group_id>/contribution-approval-setting/` | `OWNER`/`ADMIN`: strict boolean `require_contribution_approval`. |
| `GET`/`POST` | `/api/groups/<uuid:group_id>/payments/` | List or submit outbound `PaymentRequest` (requires `amount`, `recipient_name`, `payment_reason`, `description`). |
| `POST` | `/api/payments/<uuid:payment_id>/decision/` | `OWNER`/`ADMIN`: `APPROVE` or `REJECT`. |
| `GET`/`POST` | `/api/transfers/` | List internal transfers or atomically transfer same-currency demo funds between active groups (`source_group_id`, `destination_group_id` or `destination_invitation_code`, optional `recipient_email`, `amount`, `payment_reason`, `description`, `idempotency_key`). |
| `GET` | `/api/groups/<uuid:group_id>/transactions/` | Group transaction history (`TransactionSerializer`). |
| `POST` | `/api/transactions/<uuid:tx_id>/reverse/` | `OWNER`/`ADMIN`: post an immutable `REVERSAL` entry (`reason` + `idempotency_key`; single-sided internal transfers rejected). |

---

## 4. Admin Controls, Recurring, Notifications, Analytics & Chat

- `GET`/`POST /api/groups/<uuid:group_id>/admin-controls/` & `/limits/` & `/members/<uuid:membership_id>/` & `/freeze/`
- `GET`/`POST /api/groups/<uuid:group_id>/recurring-payments/`, `/run-due/`, `POST /api/recurring-payments/<uuid:recurring_id>/status/`
- `GET /api/groups/<uuid:group_id>/analytics/` — Includes `fair_share_per_member`, `settlement_plan` (minimal-transfer equalize plan), `member_breakdown`, and series.
- `GET /api/notifications/`, `POST /api/notifications/mark-all-read/`, `POST /api/notifications/<uuid:notif_id>/read/`
- `POST /api/groups/<uuid:group_id>/announcements/`
- `GET`/`POST /api/groups/<uuid:group_id>/chat/` — Active-member group communication thread.
