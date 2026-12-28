# SharePay — Database Documentation (`DATABASE_DOCUMENTATION.md`)

**Engine:** PostgreSQL 16+ / 17+ (`psycopg 3.3.10`)  
**Decimal Precision:** `Decimal(19, 4)` across all monetary & limit fields (`max_digits=19, decimal_places=4`)  
**Primary Keys:** `UUIDField` (`uuid.uuid4`) across all domain models except `AuditLog` (`BigAutoField` append-only sequence)

---

## 1. Entity Inventory (15 Models in `core/models.py`)

| Model | Purpose | Key Constraints & Indexes |
|---|---|---|
| `User` | Custom auth user (`USERNAME_FIELD = 'email'`) | Unique `email`; `platform_role` (`USER`, `PLATFORM_ADMIN`, `SUPER_ADMIN`); `mfa_enabled`, `mfa_secret`; indexes on `email`, `platform_role` |
| `UserProfile` | User profile & payout settings | `OneToOneField` to `User`; `profile_picture` (`ImageField`); `CheckConstraint` `1 <= kyc_tier <= 3` |
| `Group` | Shared account container | Unique `slug`, unique `invitation_code` (`SV-...`); `max_members` (`default=10`); `CheckConstraint` `chk_group_max_members_2_to_10` (`2 <= max_members <= 10`) & `target_amount >= 0` |
| `GroupMembership` | User ↔ Group RBAC membership | Roles: `OWNER`, `ADMIN`, `MEMBER`, `VIEWER`; Status: `ACTIVE`, `SUSPENDED`, `LEFT`; `UniqueConstraint(group, user)` & partial `UniqueConstraint` `uniq_one_active_admin_per_group`; non-neg `individual_spending_limit` |
| `GroupWallet` | 1:1 shared treasury wallet | Three balance buckets: `available_balance`, `pending_balance`, `reserved_balance` (all `CheckConstraint >= 0`); optimistic `version` counter; `status` (`ACTIVE`, `FROZEN`, `CLOSED`) |
| `Transaction` | Immutable ledger records | Types: `DEPOSIT`, `PAYOUT`, `RESERVE`, `RELEASE`, `FEE`, `REFUND`, `REVERSAL`, `TRANSFER_OUT`, `TRANSFER_IN`, `RECURRING_PAYOUT`; unique `reference_code` & `idempotency_key`; blocks `save()`/`delete()` once `SETTLED`; `amount > 0` & balances `>= 0` |
| `ContributionRequest` | Inbound member contributions | Methods: `CARD`, `ACH`, `WIRE`, `UPI`; Statuses include `PENDING_APPROVAL`, `PENDING` (ACH settlement queue), `SETTLED`, `REJECTED`; unique `idempotency_key` |
| `PaymentRequest` | Outbound payment workflow | Mandatory 7 `PaymentReason` values (`HOUSE_RENT`, `ELECTRICITY`, `WATER`, `GROCERIES`, `INTERNET`, `FOOD`, `OTHER_EXPENSES`); reservation hold (`RESERVE`) until settled/rejected |
| `SpendingLimit` | Group caps & governance rules | 1:1 with `Group`; `auto_approve_limit`, `single_transaction_max`, `daily/weekly/monthly_payout_cap`, `member_payments_enabled`, `require_contribution_approval` |
| `RecurringPayment` | Scheduled demo payouts | Frequencies: `WEEKLY`, `BIWEEKLY`, `MONTHLY`, `QUARTERLY`, `CUSTOM`; status `ACTIVE`/`PAUSED`/`CANCELLED`/`COMPLETED` |
| `RecurringPaymentExecution` | Per-occurrence execution lock | `UniqueConstraint(recurring_payment, scheduled_for)` prevents duplicate execution on the same due date |
| `Notification` | In-app notification center | Scoped to `recipient` & optional `group`; indexed by read state & created timestamp |
| `GroupInvitation` | Tokenized email group invites | Signed token, `expires_at`, status (`PENDING`, `ACCEPTED`, `REVOKED`, `EXPIRED`) |
| `AuditLog` | Append-only governance trail | Immutable `save()` updates / `delete()` blocked at model and Django Admin layers |
| `GroupMessage` | Member communication chat | Scoped to active `Group` members (`sender`, `body`, `created_at`) |

---

## 2. Migration History (`core/migrations/`)
- `0001`–`0009`: Initial schema, profile avatars, group invite/capacity, contribution/payment workflow, spending limits, recurring execution deduplication, notification types.
- `0010_groupmessage.py`: Added `GroupMessage` model for group communication (`/chat/`).
- `0011_remove_group_chk_group_max_members_10_to_20_and_more.py`: Added `User.mfa_secret`, added `TRANSFER_OUT`/`TRANSFER_IN` `TransactionType` choices, safely clamped existing `Group.max_members` rows to `2..10` via `RunPython`, and replaced `chk_group_max_members_10_to_20` with `chk_group_max_members_2_to_10`.
