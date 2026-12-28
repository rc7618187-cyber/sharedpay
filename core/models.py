import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


def generate_invitation_code():
    """Generate a unique, readable group invitation code like SV-A1B2C3D4."""
    return f'SV-{secrets.token_hex(4).upper()}'


class CurrencyChoices(models.TextChoices):
    USD = 'USD', 'USD ($)'
    EUR = 'EUR', 'EUR (€)'
    GBP = 'GBP', 'GBP (£)'
    INR = 'INR', 'INR (₹)'


class User(AbstractUser):
    """Platform user account supporting standard users and platform compliance admins."""

    class PlatformRole(models.TextChoices):
        USER = 'USER', 'Standard User'
        PLATFORM_ADMIN = 'PLATFORM_ADMIN', 'Platform Admin'
        SUPER_ADMIN = 'SUPER_ADMIN', 'Super Admin'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    platform_role = models.CharField(
        max_length=20,
        choices=PlatformRole.choices,
        default=PlatformRole.USER,
    )
    is_email_verified = models.BooleanField(default=False)
    mfa_enabled = models.BooleanField(default=False)
    mfa_secret = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    class Meta:
        indexes = [
            models.Index(fields=['email'], name='idx_user_email'),
            models.Index(fields=['platform_role'], name='idx_user_platform_role'),
        ]

    def __str__(self):
        return self.email


class UserProfile(models.Model):
    """Extended KYC, payout bank metadata, and notification preferences for a User."""

    class KYCStatus(models.TextChoices):
        UNVERIFIED = 'UNVERIFIED', 'Unverified'
        PENDING = 'PENDING', 'Pending Review'
        VERIFIED = 'VERIFIED', 'Verified'
        REJECTED = 'REJECTED', 'Rejected'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='profile',
    )
    full_name = models.CharField(max_length=150)
    phone_number = models.CharField(max_length=32, blank=True)
    profile_picture = models.ImageField(
        upload_to='profile_pictures/',
        null=True,
        blank=True,
    )
    default_currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    kyc_status = models.CharField(
        max_length=16,
        choices=KYCStatus.choices,
        default=KYCStatus.UNVERIFIED,
    )
    kyc_tier = models.PositiveSmallIntegerField(default=1)
    timezone = models.CharField(max_length=64, default='UTC')
    payout_bank_name = models.CharField(max_length=120, blank=True)
    payout_account_last4 = models.CharField(max_length=4, blank=True)
    notify_deposits = models.BooleanField(default=True)
    notify_approvals = models.BooleanField(default=True)
    notify_security = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(kyc_tier__gte=1) & Q(kyc_tier__lte=3),
                name='chk_profile_kyc_tier_range',
            ),
        ]

    def __str__(self):
        return f'{self.full_name} ({self.user.email})'


class Group(models.Model):
    """Shared account group uniting members around one governed shared wallet."""

    class Status(models.TextChoices):
        PENDING_APPROVAL = 'PENDING_APPROVAL', 'Pending Platform Approval'
        ACTIVE = 'ACTIVE', 'Active'
        FROZEN = 'FROZEN', 'Frozen'
        ARCHIVED = 'ARCHIVED', 'Archived'
        REJECTED = 'REJECTED', 'Rejected'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    description = models.TextField(blank=True)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    target_amount = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('0.0000'),
    )
    max_members = models.PositiveSmallIntegerField(default=10)
    invitation_code = models.CharField(
        max_length=24,
        unique=True,
        default=generate_invitation_code,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='owned_groups',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_groups',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', '-created_at'], name='idx_group_status_created'),
            models.Index(fields=['owner'], name='idx_group_owner'),
            models.Index(fields=['invitation_code'], name='idx_group_invite_code'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(target_amount__gte=Decimal('0.0000')),
                name='chk_group_target_non_negative',
            ),
            models.CheckConstraint(
                condition=Q(max_members__gte=2) & Q(max_members__lte=10),
                name='chk_group_max_members_2_to_10',
            ),
        ]

    def __str__(self):
        return f'{self.name} ({self.currency})'


class GroupMembership(models.Model):
    """Maps users to groups with scoped RBAC roles."""

    class Role(models.TextChoices):
        OWNER = 'OWNER', 'Group Owner'
        ADMIN = 'ADMIN', 'Group Admin'
        MEMBER = 'MEMBER', 'Group Member'
        VIEWER = 'VIEWER', 'Group Viewer'

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        LEFT = 'LEFT', 'Left'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name='memberships',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='group_memberships',
    )
    role = models.CharField(
        max_length=12,
        choices=Role.choices,
        default=Role.MEMBER,
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    individual_spending_limit = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        null=True,
        blank=True,
    )
    can_make_payments = models.BooleanField(default=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'user'],
                name='uniq_group_membership_user',
            ),
            models.UniqueConstraint(
                fields=['group'],
                condition=Q(role='ADMIN', status='ACTIVE'),
                name='uniq_one_active_admin_per_group',
            ),
            models.CheckConstraint(
                condition=Q(individual_spending_limit__isnull=True)
                | Q(individual_spending_limit__gte=Decimal('0.0000')),
                name='chk_membership_individual_limit_non_neg',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'status'], name='idx_membership_user_status'),
            models.Index(fields=['group', 'role'], name='idx_membership_group_role'),
        ]

    def __str__(self):
        return f'{self.user.email} -> {self.group.name} [{self.role}]'


class GroupWallet(models.Model):
    """Dedicated financial wallet for a single Group with strict non-negative buckets."""

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        FROZEN = 'FROZEN', 'Frozen'
        CLOSED = 'CLOSED', 'Closed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.OneToOneField(
        Group,
        on_delete=models.PROTECT,
        related_name='wallet',
    )
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    available_balance = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('0.0000'),
    )
    pending_balance = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('0.0000'),
    )
    reserved_balance = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('0.0000'),
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    frozen_by_platform = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(available_balance__gte=Decimal('0.0000')),
                name='chk_wallet_available_non_neg',
            ),
            models.CheckConstraint(
                condition=Q(pending_balance__gte=Decimal('0.0000')),
                name='chk_wallet_pending_non_neg',
            ),
            models.CheckConstraint(
                condition=Q(reserved_balance__gte=Decimal('0.0000')),
                name='chk_wallet_reserved_non_neg',
            ),
        ]
        indexes = [
            models.Index(fields=['status'], name='idx_wallet_status'),
        ]

    def clean(self):
        if self.group_id and self.currency != self.group.currency:
            raise ValidationError('Wallet currency must match the parent group currency.')

    def __str__(self):
        return f'Wallet({self.group.name}): {self.available_balance} {self.currency}'


class Transaction(models.Model):
    """
    Immutable financial ledger record bound to a specific Group, GroupWallet, and initiating User.
    """

    class TransactionType(models.TextChoices):
        DEPOSIT = 'DEPOSIT', 'Deposit'
        PAYOUT = 'PAYOUT', 'Payout'
        RESERVE = 'RESERVE', 'Reserve Hold'
        RELEASE = 'RELEASE', 'Reserve Release'
        FEE = 'FEE', 'Platform Fee'
        REFUND = 'REFUND', 'Refund'
        REVERSAL = 'REVERSAL', 'Reversal Correction'
        TRANSFER_OUT = 'TRANSFER_OUT', 'Internal Transfer Out'
        TRANSFER_IN = 'TRANSFER_IN', 'Internal Transfer In'
        RECURRING_PAYOUT = 'RECURRING_PAYOUT', 'Recurring Payout'

    class Direction(models.TextChoices):
        CREDIT = 'CREDIT', 'Credit'
        DEBIT = 'DEBIT', 'Debit'
        INTERNAL = 'INTERNAL', 'Internal Bucket Transfer'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        RESERVED = 'RESERVED', 'Reserved'
        SETTLED = 'SETTLED', 'Settled'
        FAILED = 'FAILED', 'Failed'
        REJECTED = 'REJECTED', 'Rejected'
        CANCELLED = 'CANCELLED', 'Cancelled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.PROTECT,
        related_name='transactions',
    )
    wallet = models.ForeignKey(
        GroupWallet,
        on_delete=models.PROTECT,
        related_name='transactions',
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='initiated_transactions',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='approved_transactions',
    )
    transaction_type = models.CharField(
        max_length=24,
        choices=TransactionType.choices,
    )
    direction = models.CharField(
        max_length=12,
        choices=Direction.choices,
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    balance_before = models.DecimalField(max_digits=19, decimal_places=4)
    balance_after = models.DecimalField(max_digits=19, decimal_places=4)
    reference_code = models.CharField(max_length=64, unique=True)
    idempotency_key = models.CharField(max_length=128, unique=True)
    counterparty_name = models.CharField(max_length=150, blank=True)
    reason_label = models.CharField(max_length=64, blank=True)
    reversed_transaction = models.OneToOneField(
        'self',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reversal_entry',
    )
    description = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.0000')),
                name='chk_tx_amount_positive',
            ),
            models.CheckConstraint(
                condition=Q(balance_before__gte=Decimal('0.0000'))
                & Q(balance_after__gte=Decimal('0.0000')),
                name='chk_tx_balances_non_neg',
            ),
        ]
        indexes = [
            models.Index(fields=['group', '-created_at'], name='idx_tx_group_created'),
            models.Index(fields=['wallet', 'status', '-created_at'], name='idx_tx_wallet_status'),
            models.Index(fields=['initiated_by', '-created_at'], name='idx_tx_initiator_created'),
        ]

    def clean(self):
        if self.wallet_id and self.group_id and self.wallet.group_id != self.group_id:
            raise ValidationError('Transaction group must match the wallet group.')
        if self.wallet_id and self.currency != self.wallet.currency:
            raise ValidationError('Transaction currency must match the wallet currency.')

    def save(self, *args, **kwargs):
        if not self._state.adding:
            existing_status = (
                Transaction.objects.filter(pk=self.pk)
                .values_list('status', flat=True)
                .first()
            )
            if existing_status == self.Status.SETTLED:
                raise ValidationError(
                    'Completed transactions are immutable and cannot be modified. Use a reversal entry instead.'
                )
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status == self.Status.SETTLED:
            raise ValidationError(
                'Completed transactions are immutable and cannot be deleted. Use a reversal entry instead.'
            )
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.reference_code} | {self.transaction_type} {self.amount} {self.currency}'


class ContributionRequest(models.Model):
    """Inbound member deposit/contribution into a group's shared wallet."""

    class PaymentMethod(models.TextChoices):
        CARD = 'CARD', 'Card'
        ACH = 'ACH', 'ACH Bank Transfer'
        WIRE = 'WIRE', 'Wire Transfer'
        UPI = 'UPI', 'UPI'

    class Status(models.TextChoices):
        INITIATED = 'INITIATED', 'Initiated'
        PENDING_APPROVAL = 'PENDING_APPROVAL', 'Pending Admin Approval'
        PENDING = 'PENDING', 'Pending Settlement'
        SETTLED = 'SETTLED', 'Settled'
        REJECTED = 'REJECTED', 'Rejected'
        FAILED = 'FAILED', 'Failed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.PROTECT,
        related_name='contribution_requests',
    )
    wallet = models.ForeignKey(
        GroupWallet,
        on_delete=models.PROTECT,
        related_name='contribution_requests',
    )
    contributor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='contribution_requests',
    )
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    payment_method = models.CharField(
        max_length=16,
        choices=PaymentMethod.choices,
        default=PaymentMethod.CARD,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.INITIATED,
    )
    idempotency_key = models.CharField(max_length=128, unique=True)
    transaction = models.OneToOneField(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='contribution_request',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reviewed_contributions',
    )
    decision_note = models.CharField(max_length=255, blank=True)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.0000')),
                name='chk_contrib_amount_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['group', 'status', '-created_at'], name='idx_contrib_group_status'),
            models.Index(fields=['contributor', '-created_at'], name='idx_contrib_user_created'),
        ]

    def clean(self):
        if self.wallet_id and self.group_id and self.wallet.group_id != self.group_id:
            raise ValidationError('ContributionRequest group must match the wallet group.')
        if self.wallet_id and self.currency != self.wallet.currency:
            raise ValidationError('ContributionRequest currency must match the wallet currency.')

    def __str__(self):
        return f'Contribution {self.amount} {self.currency} by {self.contributor.email}'


class PaymentRequest(models.Model):
    """Outbound group payout, bill payment, or member reimbursement request."""

    class RequestType(models.TextChoices):
        BANK_PAYOUT = 'BANK_PAYOUT', 'Bank Payout'
        BILL_PAY = 'BILL_PAY', 'Merchant / Bill Pay'
        REIMBURSEMENT = 'REIMBURSEMENT', 'Member Reimbursement'

    class PaymentReason(models.TextChoices):
        HOUSE_RENT = 'HOUSE_RENT', 'House rent'
        ELECTRICITY = 'ELECTRICITY', 'Electricity'
        WATER = 'WATER', 'Water'
        GROCERIES = 'GROCERIES', 'Groceries'
        INTERNET = 'INTERNET', 'Internet'
        FOOD = 'FOOD', 'Food'
        OTHER_EXPENSES = 'OTHER_EXPENSES', 'Other expenses'

    class Status(models.TextChoices):
        PENDING_GROUP_APPROVAL = 'PENDING_GROUP_APPROVAL', 'Pending Group Approval'
        PENDING_PLATFORM_REVIEW = 'PENDING_PLATFORM_REVIEW', 'Pending Platform Review'
        APPROVED = 'APPROVED', 'Approved'
        PROCESSING = 'PROCESSING', 'Processing'
        SETTLED = 'SETTLED', 'Settled'
        REJECTED = 'REJECTED', 'Rejected'
        CANCELLED = 'CANCELLED', 'Cancelled'
        FAILED = 'FAILED', 'Failed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.PROTECT,
        related_name='payment_requests',
    )
    wallet = models.ForeignKey(
        GroupWallet,
        on_delete=models.PROTECT,
        related_name='payment_requests',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='submitted_payment_requests',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reviewed_payment_requests',
    )
    request_type = models.CharField(
        max_length=20,
        choices=RequestType.choices,
        default=RequestType.BANK_PAYOUT,
    )
    recipient_name = models.CharField(max_length=150)
    recipient_details = models.JSONField(default=dict, blank=True)
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    payment_reason = models.CharField(
        max_length=24,
        choices=PaymentReason.choices,
        default=PaymentReason.OTHER_EXPENSES,
    )
    reason = models.CharField(max_length=255)
    payment_date = models.DateField(default=timezone.localdate)
    receipt_reference = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=28,
        choices=Status.choices,
        default=Status.PENDING_GROUP_APPROVAL,
    )
    requires_platform_review = models.BooleanField(default=False)
    idempotency_key = models.CharField(max_length=128, unique=True)
    reserve_transaction = models.OneToOneField(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reserved_payment_request',
    )
    settlement_transaction = models.OneToOneField(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='settled_payment_request',
    )
    decision_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.0000')),
                name='chk_payreq_amount_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['group', 'status', '-created_at'], name='idx_payreq_group_status'),
            models.Index(fields=['requested_by', '-created_at'], name='idx_payreq_user_created'),
        ]

    def clean(self):
        if self.wallet_id and self.group_id and self.wallet.group_id != self.group_id:
            raise ValidationError('PaymentRequest group must match the wallet group.')
        if self.wallet_id and self.currency != self.wallet.currency:
            raise ValidationError('PaymentRequest currency must match the wallet currency.')

    def __str__(self):
        return f'PaymentRequest({self.recipient_name}: {self.amount} {self.currency})'


class SpendingLimit(models.Model):
    """Per-group spending caps and approval governance policy."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.OneToOneField(
        Group,
        on_delete=models.CASCADE,
        related_name='spending_limit',
    )
    auto_approve_limit = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('50.0000'),
    )
    single_transaction_max = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('5000.0000'),
    )
    daily_payout_cap = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('2500.0000'),
    )
    weekly_payout_cap = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('10000.0000'),
    )
    monthly_payout_cap = models.DecimalField(
        max_digits=19,
        decimal_places=4,
        default=Decimal('25000.0000'),
    )
    required_admin_approvals = models.PositiveSmallIntegerField(default=1)
    allow_self_approval = models.BooleanField(default=False)
    member_payments_enabled = models.BooleanField(default=True)
    require_contribution_approval = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_spending_limits',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(auto_approve_limit__gte=Decimal('0.0000'))
                    & Q(single_transaction_max__gte=Decimal('0.0000'))
                    & Q(daily_payout_cap__gte=Decimal('0.0000'))
                    & Q(weekly_payout_cap__gte=Decimal('0.0000'))
                    & Q(monthly_payout_cap__gte=Decimal('0.0000'))
                    & Q(required_admin_approvals__gte=1)
                ),
                name='chk_spending_limits_valid',
            ),
        ]

    def __str__(self):
        return f'SpendingLimit({self.group.name})'


class RecurringPayment(models.Model):
    """Scheduled recurring demo contribution or outbound payout linked to a Group."""

    class Direction(models.TextChoices):
        CONTRIBUTION = 'CONTRIBUTION', 'Recurring Contribution'
        PAYOUT = 'PAYOUT', 'Recurring Payout'

    class Frequency(models.TextChoices):
        WEEKLY = 'WEEKLY', 'Weekly'
        BIWEEKLY = 'BIWEEKLY', 'Bi-Weekly'
        MONTHLY = 'MONTHLY', 'Monthly'
        QUARTERLY = 'QUARTERLY', 'Quarterly'
        CUSTOM = 'CUSTOM', 'Custom Interval (Days)'

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        PAUSED = 'PAUSED', 'Paused'
        CANCELLED = 'CANCELLED', 'Cancelled'
        COMPLETED = 'COMPLETED', 'Completed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name='recurring_payments',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='recurring_payments',
    )
    title = models.CharField(max_length=150)
    direction = models.CharField(
        max_length=16,
        choices=Direction.choices,
        default=Direction.PAYOUT,
    )
    recipient_or_rail = models.CharField(max_length=150)
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    payment_reason = models.CharField(
        max_length=24,
        choices=PaymentRequest.PaymentReason.choices,
        default=PaymentRequest.PaymentReason.OTHER_EXPENSES,
    )
    description = models.CharField(max_length=255, blank=True)
    frequency = models.CharField(
        max_length=16,
        choices=Frequency.choices,
        default=Frequency.MONTHLY,
    )
    custom_interval_days = models.PositiveIntegerField(null=True, blank=True)
    start_date = models.DateField(default=timezone.localdate)
    end_date = models.DateField(null=True, blank=True)
    next_run_date = models.DateField()
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_upcoming_notified_for = models.DateField(null=True, blank=True)
    last_failure_reason = models.CharField(max_length=255, blank=True)
    failure_count = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    requires_approval = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.0000')),
                name='chk_recurring_amount_positive',
            ),
            models.CheckConstraint(
                condition=Q(custom_interval_days__isnull=True)
                | Q(custom_interval_days__gte=1),
                name='chk_recurring_custom_interval_pos',
            ),
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=F('start_date')),
                name='chk_recurring_end_after_start',
            ),
        ]
        indexes = [
            models.Index(fields=['status', 'next_run_date'], name='idx_recurring_status_next'),
            models.Index(fields=['group', 'status'], name='idx_recurring_group_status'),
        ]

    def clean(self):
        if self.frequency == self.Frequency.CUSTOM and (
            not self.custom_interval_days or self.custom_interval_days < 1
        ):
            raise ValidationError(
                'Custom frequency requires a positive interval in days (>= 1).'
            )
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError('End date cannot be earlier than start date.')

    def __str__(self):
        return f'{self.title} ({self.frequency} - {self.amount} {self.currency})'


class RecurringPaymentExecution(models.Model):
    """Idempotent execution log for each scheduled recurring demo payment occurrence."""

    class Status(models.TextChoices):
        SUCCESS = 'SUCCESS', 'Success'
        FAILED = 'FAILED', 'Failed'
        SKIPPED = 'SKIPPED', 'Skipped'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recurring_payment = models.ForeignKey(
        RecurringPayment,
        on_delete=models.CASCADE,
        related_name='executions',
    )
    scheduled_for = models.DateField()
    status = models.CharField(max_length=16, choices=Status.choices)
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(
        max_length=3,
        choices=CurrencyChoices.choices,
        default=CurrencyChoices.USD,
    )
    idempotency_key = models.CharField(max_length=128, unique=True)
    transaction = models.OneToOneField(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='recurring_execution',
    )
    payment_request = models.OneToOneField(
        PaymentRequest,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='recurring_execution',
    )
    error_message = models.CharField(max_length=255, blank=True)
    executed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['recurring_payment', 'scheduled_for'],
                name='uniq_recurring_exec_per_due_date',
            ),
        ]
        indexes = [
            models.Index(
                fields=['recurring_payment', '-executed_at'],
                name='idx_recexec_schedule_time',
            ),
        ]

    def __str__(self):
        return f'{self.recurring_payment.title} [{self.scheduled_for}] -> {self.status}'


class Notification(models.Model):
    """In-app notifications for invitations, deposits, approvals, and security alerts."""

    class NotificationType(models.TextChoices):
        INVITE = 'INVITE', 'Group Invitation'
        DEPOSIT = 'DEPOSIT', 'Wallet Deposit'
        PAYMENT_REQUEST = 'PAYMENT_REQUEST', 'Payment Request'
        PAYMENT_SUCCESS = 'PAYMENT_SUCCESS', 'Payment Succeeded'
        PAYMENT_FAILED = 'PAYMENT_FAILED', 'Payment Failed'
        APPROVAL = 'APPROVAL', 'Approval Decision'
        RECURRING_UPCOMING = 'RECURRING_UPCOMING', 'Upcoming Recurring Payment'
        RECURRING_SUCCESS = 'RECURRING_SUCCESS', 'Recurring Payment Succeeded'
        RECURRING_FAILED = 'RECURRING_FAILED', 'Recurring Payment Failed'
        LIMIT_WARNING = 'LIMIT_WARNING', 'Spending Limit Warning'
        ANNOUNCEMENT = 'ANNOUNCEMENT', 'Group Announcement'
        SECURITY = 'SECURITY', 'Security Alert'
        SYSTEM = 'SYSTEM', 'System Notice'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    notification_type = models.CharField(
        max_length=20,
        choices=NotificationType.choices,
        default=NotificationType.SYSTEM,
    )
    title = models.CharField(max_length=150)
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    action_url = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=['recipient', 'is_read', '-created_at'],
                name='idx_notif_user_unread',
            ),
        ]

    def __str__(self):
        return f'{self.title} -> {self.recipient.email}'


class GroupInvitation(models.Model):
    """Secure token-based invitation to join a Group with a designated role."""

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        ACCEPTED = 'ACCEPTED', 'Accepted'
        DECLINED = 'DECLINED', 'Declined'
        EXPIRED = 'EXPIRED', 'Expired'
        REVOKED = 'REVOKED', 'Revoked'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name='invitations',
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='sent_invitations',
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='accepted_invitations',
    )
    invited_email = models.EmailField()
    assigned_role = models.CharField(
        max_length=12,
        choices=[
            (GroupMembership.Role.ADMIN, 'Group Admin'),
            (GroupMembership.Role.MEMBER, 'Group Member'),
            (GroupMembership.Role.VIEWER, 'Group Viewer'),
        ],
        default=GroupMembership.Role.MEMBER,
    )
    token = models.CharField(max_length=128, unique=True)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'invited_email'],
                condition=Q(status='PENDING'),
                name='uniq_pending_group_invite_email',
            ),
        ]
        indexes = [
            models.Index(fields=['invited_email', 'status'], name='idx_invite_email_status'),
            models.Index(fields=['token'], name='idx_invite_token'),
        ]

    def __str__(self):
        return f'Invite {self.invited_email} -> {self.group.name} [{self.status}]'


class AuditLog(models.Model):
    """Append-only compliance and security log capturing sensitive actions."""

    id = models.BigAutoField(primary_key=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
    )
    group = models.ForeignKey(
        Group,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
    )
    action = models.CharField(max_length=80)
    target_model = models.CharField(max_length=80)
    target_id = models.CharField(max_length=64)
    before_state = models.JSONField(null=True, blank=True)
    after_state = models.JSONField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['group', '-created_at'], name='idx_audit_group_created'),
            models.Index(fields=['actor', '-created_at'], name='idx_audit_actor_created'),
            models.Index(fields=['action', '-created_at'], name='idx_audit_action_created'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Audit logs are append-only and cannot be modified.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Audit logs are append-only and cannot be deleted.')

    def __str__(self):
        return f'[{self.created_at}] {self.action} ({self.target_model}:{self.target_id})'


class GroupMessage(models.Model):
    """Persistent, group-scoped discussion message between active group members."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name='chat_messages',
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='sent_group_messages',
    )
    body = models.TextField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['group', '-created_at'], name='idx_chat_group_created'),
        ]

    def __str__(self):
        return f'{self.sender} in {self.group.name} ({self.created_at:%Y-%m-%d %H:%M})'
