import secrets
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from dateutil.relativedelta import relativedelta
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone
from django.utils.text import slugify

from .models import (
    AuditLog,
    ContributionRequest,
    CurrencyChoices,
    Group,
    GroupInvitation,
    GroupMembership,
    GroupMessage,
    GroupWallet,
    Notification,
    PaymentRequest,
    RecurringPayment,
    RecurringPaymentExecution,
    SpendingLimit,
    Transaction,
    User,
    generate_invitation_code,
)


class DuplicateTransactionError(Exception):
    """Raised when an operation attempts to replay a conflicting idempotency key."""


class InsufficientFundsError(Exception):
    """Raised when a wallet has insufficient available or reserved balance."""


def _generate_ref(prefix='TX'):
    return f'{prefix}-{uuid.uuid4().hex[:12].upper()}'


def _parse_decimal(value, *, field_name='Amount', allow_zero=False):
    """Safely parse user-supplied monetary/limit inputs, rejecting NaN, Infinity, or malformed text."""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(f'{field_name} must be a valid decimal number.')
    if not dec.is_finite():
        raise ValidationError(f'{field_name} must be a finite number.')
    if allow_zero:
        if dec < Decimal('0.0000'):
            raise ValidationError(f'{field_name} cannot be negative.')
    elif dec <= Decimal('0.0000'):
        raise ValidationError(f'{field_name} must be positive.')
    return dec


def _assert_active_contributor(group, user, allowed_roles):
    membership = GroupMembership.objects.filter(
        group=group,
        user=user,
        status=GroupMembership.Status.ACTIVE,
    ).first()
    if not membership or membership.role not in allowed_roles:
        raise PermissionDenied('User does not have required active group permissions.')
    return membership


@transaction.atomic
def deposit_to_group_wallet(
    *,
    group,
    user,
    amount,
    idempotency_key,
    payment_method=ContributionRequest.PaymentMethod.CARD,
    note='',
    settle_immediately=True,
):
    """
    Atomically credit a GroupWallet (available or pending) and record both a
    ContributionRequest and an immutable Transaction tied to the group & user.
    Duplicate idempotency_key calls return the existing ContributionRequest safely.
    """
    idempotency_key = (str(idempotency_key or '')).strip()
    if not idempotency_key:
        raise ValidationError('A valid idempotency key is required for deposits.')

    amount = _parse_decimal(amount, field_name='Deposit amount')

    _assert_active_contributor(
        group,
        user,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        },
    )

    wallet = GroupWallet.objects.select_for_update().get(group=group)
    if group.status != Group.Status.ACTIVE:
        raise ValidationError('Cannot deposit into a non-active group.')
    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Cannot deposit into a non-active wallet.')

    existing_contrib = (
        ContributionRequest.objects.select_related('transaction')
        .filter(idempotency_key=idempotency_key)
        .first()
    )
    if existing_contrib:
        if existing_contrib.group_id != group.id or existing_contrib.amount != amount:
            raise DuplicateTransactionError(
                'Idempotency key already used for a different deposit.'
            )
        return existing_contrib

    limit = SpendingLimit.objects.filter(group=group).first()
    if limit and limit.require_contribution_approval:
        # Hold contribution as PENDING_APPROVAL without changing wallet balance until approved
        contrib = ContributionRequest.objects.create(
            group=group,
            wallet=wallet,
            contributor=user,
            amount=amount,
            currency=wallet.currency,
            payment_method=payment_method,
            status=ContributionRequest.Status.PENDING_APPROVAL,
            idempotency_key=idempotency_key,
            note=note,
        )
        admins = GroupMembership.objects.filter(
            group=group,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
            status=GroupMembership.Status.ACTIVE,
        ).select_related('user')
        for admin_m in admins:
            Notification.objects.create(
                recipient=admin_m.user,
                group=group,
                notification_type=Notification.NotificationType.DEPOSIT,
                title=f'Contribution request in {group.name}',
                message=f'{user.email} requested to contribute {amount:.2f} {wallet.currency}.',
                action_url=f'/contributions/?group={group.id}',
            )
        AuditLog.objects.create(
            actor=user,
            group=group,
            action='CONTRIBUTION_REQUESTED',
            target_model='ContributionRequest',
            target_id=str(contrib.id),
            after_state={'amount': str(amount), 'status': contrib.status},
        )
        return contrib

    if settle_immediately:
        balance_before = wallet.available_balance
        wallet.available_balance = balance_before + amount
        balance_after = wallet.available_balance
        tx_status = Transaction.Status.SETTLED
        contrib_status = ContributionRequest.Status.SETTLED
        settled_at = timezone.now()
    else:
        balance_before = wallet.pending_balance
        wallet.pending_balance = balance_before + amount
        balance_after = wallet.pending_balance
        tx_status = Transaction.Status.PENDING
        contrib_status = ContributionRequest.Status.PENDING
        settled_at = None

    wallet.version += 1
    wallet.save(
        update_fields=['available_balance', 'pending_balance', 'version', 'updated_at']
    )

    tx = Transaction.objects.create(
        group=group,
        wallet=wallet,
        initiated_by=user,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        direction=Transaction.Direction.CREDIT,
        status=tx_status,
        amount=amount,
        currency=wallet.currency,
        balance_before=balance_before,
        balance_after=balance_after,
        reference_code=_generate_ref('DEP'),
        idempotency_key=f'tx:{idempotency_key}',
        counterparty_name=f'{group.name} (Shared Wallet)',
        reason_label='Wallet Deposit',
        description=note or f'Group deposit via {payment_method}',
        settled_at=settled_at,
    )

    contrib = ContributionRequest.objects.create(
        group=group,
        wallet=wallet,
        contributor=user,
        amount=amount,
        currency=wallet.currency,
        payment_method=payment_method,
        status=contrib_status,
        idempotency_key=idempotency_key,
        transaction=tx,
        note=note,
        settled_at=settled_at,
    )

    # Notify group owner/admins of contribution activity (excluding duplicate self-alert when unnecessary)
    admin_ids = list(
        GroupMembership.objects.filter(
            group=group,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
            status=GroupMembership.Status.ACTIVE,
        ).values_list('user_id', flat=True)
    )
    for recipient_id in dict.fromkeys([user.id, *admin_ids]):
        Notification.objects.create(
            recipient_id=recipient_id,
            group=group,
            notification_type=Notification.NotificationType.DEPOSIT,
            title=f'Contribution recorded in {group.name}',
            message=f'{user.email} contributed {amount:.2f} {wallet.currency} via {payment_method} ({contrib_status}).',
            action_url=f'/contributions/?group={group.id}',
        )

    AuditLog.objects.create(
        actor=user,
        group=group,
        action='WALLET_DEPOSIT',
        target_model='Transaction',
        target_id=str(tx.id),
        before_state={'balance': str(balance_before)},
        after_state={'balance': str(balance_after), 'amount': str(amount)},
    )
    return contrib


@transaction.atomic
def approve_contribution_request(*, contribution_request, reviewer, decision_note=''):
    """
    Approve a PENDING_APPROVAL ContributionRequest (OWNER/ADMIN only) and atomically
    record the settled Transaction + update the demo wallet balance.
    """
    contrib = ContributionRequest.objects.select_for_update().get(pk=contribution_request.pk)
    if contrib.status != ContributionRequest.Status.PENDING_APPROVAL:
        raise ValidationError('Only pending contribution requests can be approved.')

    _assert_active_contributor(
        contrib.group,
        reviewer,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    wallet = GroupWallet.objects.select_for_update().get(pk=contrib.wallet_id)
    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Cannot approve contribution while wallet is frozen or closed.')

    balance_before = wallet.available_balance
    wallet.available_balance = balance_before + contrib.amount
    wallet.version += 1
    wallet.save(update_fields=['available_balance', 'version', 'updated_at'])

    now = timezone.now()
    tx = Transaction.objects.create(
        group=contrib.group,
        wallet=wallet,
        initiated_by=contrib.contributor,
        approved_by=reviewer,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        direction=Transaction.Direction.CREDIT,
        status=Transaction.Status.SETTLED,
        amount=contrib.amount,
        currency=wallet.currency,
        balance_before=balance_before,
        balance_after=wallet.available_balance,
        reference_code=_generate_ref('DEP'),
        idempotency_key=f'tx:{contrib.idempotency_key}',
        counterparty_name=f'{contrib.group.name} (Shared Wallet)',
        reason_label='Approved Contribution',
        description=contrib.note or f'Approved contribution via {contrib.payment_method}',
        settled_at=now,
    )

    contrib.status = ContributionRequest.Status.SETTLED
    contrib.reviewed_by = reviewer
    contrib.decision_note = decision_note
    contrib.reviewed_at = now
    contrib.settled_at = now
    contrib.transaction = tx
    contrib.save(
        update_fields=[
            'status',
            'reviewed_by',
            'decision_note',
            'reviewed_at',
            'settled_at',
            'transaction',
        ]
    )

    Notification.objects.create(
        recipient=contrib.contributor,
        group=contrib.group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'Contribution Approved in {contrib.group.name}',
        message=f'Your {contrib.amount:.2f} {contrib.currency} contribution was approved and added to the wallet.',
        action_url=f'/contributions/?group={contrib.group_id}',
    )
    AuditLog.objects.create(
        actor=reviewer,
        group=contrib.group,
        action='CONTRIBUTION_APPROVED',
        target_model='ContributionRequest',
        target_id=str(contrib.id),
        before_state={'balance': str(balance_before)},
        after_state={'balance': str(wallet.available_balance), 'transaction_id': str(tx.id)},
    )
    return contrib


@transaction.atomic
def reject_contribution_request(*, contribution_request, reviewer, decision_note=''):
    """Reject a PENDING_APPROVAL ContributionRequest without altering wallet balance."""
    contrib = ContributionRequest.objects.select_for_update().get(pk=contribution_request.pk)
    if contrib.status != ContributionRequest.Status.PENDING_APPROVAL:
        raise ValidationError('Only pending contribution requests can be rejected.')

    _assert_active_contributor(
        contrib.group,
        reviewer,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    contrib.status = ContributionRequest.Status.REJECTED
    contrib.reviewed_by = reviewer
    contrib.decision_note = decision_note
    contrib.reviewed_at = timezone.now()
    contrib.save(
        update_fields=['status', 'reviewed_by', 'decision_note', 'reviewed_at']
    )

    Notification.objects.create(
        recipient=contrib.contributor,
        group=contrib.group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'Contribution Declined in {contrib.group.name}',
        message=f'Your {contrib.amount:.2f} {contrib.currency} contribution request was declined.',
        action_url=f'/contributions/?group={contrib.group_id}',
    )
    AuditLog.objects.create(
        actor=reviewer,
        group=contrib.group,
        action='CONTRIBUTION_REJECTED',
        target_model='ContributionRequest',
        target_id=str(contrib.id),
        after_state={'status': contrib.status, 'reason': decision_note},
    )
    return contrib


@transaction.atomic
def clear_pending_contribution(*, contribution_request, actor, decision_note=''):
    """
    Settle a PENDING ACH ContributionRequest (OWNER/ADMIN only), moving funds
    atomically from GroupWallet.pending_balance to available_balance.
    """
    contrib = ContributionRequest.objects.select_for_update().get(pk=contribution_request.pk)
    if contrib.status != ContributionRequest.Status.PENDING:
        raise ValidationError('Only pending ACH contributions awaiting bank settlement can be cleared.')

    _assert_active_contributor(
        contrib.group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    wallet = GroupWallet.objects.select_for_update().get(pk=contrib.wallet_id)
    if contrib.group.status != Group.Status.ACTIVE:
        raise ValidationError('Cannot settle pending ACH deposits for a non-active group.')
    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Cannot settle pending ACH deposits while wallet is frozen or closed.')
    if wallet.pending_balance < contrib.amount:
        raise ValidationError('Wallet pending balance is lower than the pending contribution amount.')

    pending_before = wallet.pending_balance
    avail_before = wallet.available_balance
    wallet.pending_balance = pending_before - contrib.amount
    wallet.available_balance = avail_before + contrib.amount
    wallet.version += 1
    wallet.save(update_fields=['available_balance', 'pending_balance', 'version', 'updated_at'])

    now = timezone.now()
    if contrib.transaction_id:
        tx = Transaction.objects.select_for_update().get(pk=contrib.transaction_id)
        if tx.status != Transaction.Status.PENDING:
            raise ValidationError('Linked deposit transaction is no longer in pending state.')
        tx.status = Transaction.Status.SETTLED
        tx.approved_by = actor
        tx.balance_before = avail_before
        tx.balance_after = wallet.available_balance
        tx.reason_label = 'ACH Deposit Cleared'
        tx.settled_at = now
        tx.metadata = {
            **(tx.metadata or {}),
            'ach_cleared': True,
            'cleared_by': actor.email,
            'decision_note': decision_note,
        }
        tx.save()
    else:
        tx = Transaction.objects.create(
            group=contrib.group,
            wallet=wallet,
            initiated_by=contrib.contributor,
            approved_by=actor,
            transaction_type=Transaction.TransactionType.DEPOSIT,
            direction=Transaction.Direction.CREDIT,
            status=Transaction.Status.SETTLED,
            amount=contrib.amount,
            currency=wallet.currency,
            balance_before=avail_before,
            balance_after=wallet.available_balance,
            reference_code=_generate_ref('DEP'),
            idempotency_key=f'tx:{contrib.idempotency_key}',
            counterparty_name=f'{contrib.group.name} (Shared Wallet)',
            reason_label='ACH Deposit Cleared',
            description=contrib.note or f'Cleared ACH deposit via {contrib.payment_method}',
            metadata={'ach_cleared': True, 'cleared_by': actor.email},
            settled_at=now,
        )
        contrib.transaction = tx

    contrib.status = ContributionRequest.Status.SETTLED
    contrib.reviewed_by = actor
    contrib.decision_note = decision_note
    contrib.reviewed_at = now
    contrib.settled_at = now
    contrib.save(
        update_fields=[
            'status',
            'reviewed_by',
            'decision_note',
            'reviewed_at',
            'settled_at',
            'transaction',
        ]
    )

    Notification.objects.create(
        recipient=contrib.contributor,
        group=contrib.group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'ACH Deposit Cleared in {contrib.group.name}',
        message=f'Your pending {contrib.amount:.2f} {contrib.currency} ACH deposit cleared into the available demo balance.',
        action_url=f'/contributions/?group={contrib.group_id}',
    )
    AuditLog.objects.create(
        actor=actor,
        group=contrib.group,
        action='ACH_CONTRIBUTION_CLEARED',
        target_model='ContributionRequest',
        target_id=str(contrib.id),
        before_state={'available_balance': str(avail_before), 'pending_balance': str(pending_before)},
        after_state={
            'available_balance': str(wallet.available_balance),
            'pending_balance': str(wallet.pending_balance),
            'transaction_id': str(tx.id),
        },
    )
    return contrib


@transaction.atomic
def execute_internal_transfer(
    *,
    source_group,
    destination_group,
    actor,
    amount,
    payment_reason,
    description,
    idempotency_key,
    recipient_user=None,
):
    """
    Atomically transfer simulated demo funds from one active GroupWallet to another
    active same-currency GroupWallet using deterministic UUID row locking.
    """
    idempotency_key = (str(idempotency_key or '')).strip()
    if not idempotency_key:
        raise ValidationError('A valid idempotency key is required for internal transfers.')

    amount = _parse_decimal(amount, field_name='Transfer amount')
    if not payment_reason or payment_reason not in PaymentRequest.PaymentReason.values:
        raise ValidationError('A valid payment reason is required for internal transfers.')

    description = (description or '').strip()
    if not description:
        raise ValidationError('A transfer description is required.')

    if source_group.id == destination_group.id:
        raise ValidationError('Source and destination shared accounts must be different.')
    if source_group.status != Group.Status.ACTIVE:
        raise ValidationError('Source shared account must be active.')
    if destination_group.status != Group.Status.ACTIVE:
        raise ValidationError('Destination shared account must be active.')
    if source_group.currency != destination_group.currency:
        raise ValidationError(
            f'Currency mismatch: cannot transfer from {source_group.currency} to {destination_group.currency}.'
        )

    membership = _assert_active_contributor(
        source_group,
        actor,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        },
    )
    if not membership.can_make_payments:
        raise PermissionDenied('Payments and transfers are disabled for your membership.')

    limit = SpendingLimit.objects.filter(group=source_group).first()
    if limit and membership.role == GroupMembership.Role.MEMBER and not limit.member_payments_enabled:
        raise PermissionDenied('Member payments and transfers are disabled by the Group Administrator.')
    if limit and amount > limit.single_transaction_max:
        raise ValidationError('Transfer amount exceeds the source group single-transaction limit.')

    if recipient_user is not None:
        is_dest_member = GroupMembership.objects.filter(
            group=destination_group,
            user=recipient_user,
            status=GroupMembership.Status.ACTIVE,
        ).exists()
        if not is_dest_member:
            raise ValidationError('Selected recipient user is not an active member of the destination group.')

    # Lock both wallets in deterministic UUID order to avoid PostgreSQL deadlocks.
    ordered_group_ids = sorted([source_group.id, destination_group.id], key=lambda gid: str(gid))
    locked_wallets = {
        w.group_id: w
        for w in GroupWallet.objects.select_for_update()
        .filter(group_id__in=ordered_group_ids)
        .order_by('group_id')
    }
    source_wallet = locked_wallets[source_group.id]
    dest_wallet = locked_wallets[destination_group.id]

    existing_out = Transaction.objects.filter(idempotency_key=f'xfer-out:{idempotency_key}').first()
    if existing_out:
        existing_in = Transaction.objects.filter(idempotency_key=f'xfer-in:{idempotency_key}').first()
        pair_group_id = (existing_out.metadata or {}).get('destination_group_id')
        if (
            existing_out.group_id != source_group.id
            or pair_group_id != str(destination_group.id)
            or existing_out.amount != amount
            or not existing_in
        ):
            raise DuplicateTransactionError('Idempotency key already used for a different transfer.')
        return existing_out, existing_in

    if source_wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Source shared wallet is currently frozen or closed.')
    if dest_wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Destination shared wallet is currently frozen or closed.')
    if source_wallet.available_balance < amount:
        raise InsufficientFundsError('Insufficient available balance in the source shared account.')

    src_before = source_wallet.available_balance
    dst_before = dest_wallet.available_balance
    source_wallet.available_balance = src_before - amount
    source_wallet.version += 1
    dest_wallet.available_balance = dst_before + amount
    dest_wallet.version += 1

    source_wallet.save(update_fields=['available_balance', 'version', 'updated_at'])
    dest_wallet.save(update_fields=['available_balance', 'version', 'updated_at'])

    now = timezone.now()
    reason_label = PaymentRequest.PaymentReason(payment_reason).label
    dest_label = (
        f'{destination_group.name} ({recipient_user.email})'
        if recipient_user is not None
        else destination_group.name
    )
    out_ref = _generate_ref('XFR')
    in_ref = _generate_ref('XFI')

    out_tx = Transaction.objects.create(
        group=source_group,
        wallet=source_wallet,
        initiated_by=actor,
        approved_by=actor,
        transaction_type=Transaction.TransactionType.TRANSFER_OUT,
        direction=Transaction.Direction.DEBIT,
        status=Transaction.Status.SETTLED,
        amount=amount,
        currency=source_wallet.currency,
        balance_before=src_before,
        balance_after=source_wallet.available_balance,
        reference_code=out_ref,
        idempotency_key=f'xfer-out:{idempotency_key}',
        counterparty_name=dest_label,
        reason_label=reason_label,
        description=f'[{reason_label}] Internal transfer to {dest_label}: {description}'[:255],
        metadata={
            'internal_transfer': True,
            'destination_group_id': str(destination_group.id),
            'destination_group_name': destination_group.name,
            'recipient_user_id': str(recipient_user.id) if recipient_user else '',
            'recipient_email': recipient_user.email if recipient_user else '',
            'paired_reference': in_ref,
            'payment_reason': payment_reason,
            'demo_money': True,
        },
        settled_at=now,
    )

    in_tx = Transaction.objects.create(
        group=destination_group,
        wallet=dest_wallet,
        initiated_by=recipient_user or actor,
        approved_by=actor,
        transaction_type=Transaction.TransactionType.TRANSFER_IN,
        direction=Transaction.Direction.CREDIT,
        status=Transaction.Status.SETTLED,
        amount=amount,
        currency=dest_wallet.currency,
        balance_before=dst_before,
        balance_after=dest_wallet.available_balance,
        reference_code=in_ref,
        idempotency_key=f'xfer-in:{idempotency_key}',
        counterparty_name=f'{source_group.name} ({actor.email})',
        reason_label=reason_label,
        description=f'[{reason_label}] Internal transfer from {source_group.name}: {description}'[:255],
        metadata={
            'internal_transfer': True,
            'source_group_id': str(source_group.id),
            'source_group_name': source_group.name,
            'sender_email': actor.email,
            'paired_reference': out_ref,
            'payment_reason': payment_reason,
            'demo_money': True,
        },
        settled_at=now,
    )

    Notification.objects.create(
        recipient=actor,
        group=source_group,
        notification_type=Notification.NotificationType.PAYMENT_SUCCESS,
        title=f'Internal Transfer Sent ({source_group.name})',
        message=f'Transferred {amount:.2f} {source_wallet.currency} to {dest_label} ({out_ref}).',
        action_url=f'/transfers/?group={source_group.id}',
    )
    dest_notify_ids = list(
        GroupMembership.objects.filter(
            group=destination_group,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
            status=GroupMembership.Status.ACTIVE,
        ).values_list('user_id', flat=True)
    )
    if recipient_user is not None:
        dest_notify_ids.append(recipient_user.id)
    for uid in dict.fromkeys(dest_notify_ids):
        Notification.objects.create(
            recipient_id=uid,
            group=destination_group,
            notification_type=Notification.NotificationType.DEPOSIT,
            title=f'Internal Transfer Received ({destination_group.name})',
            message=f'Received {amount:.2f} {dest_wallet.currency} from {source_group.name} via {actor.email} ({in_ref}).',
            action_url=f'/transactions/?group={destination_group.id}',
        )

    AuditLog.objects.create(
        actor=actor,
        group=source_group,
        action='INTERNAL_TRANSFER_COMPLETED',
        target_model='Transaction',
        target_id=str(out_tx.id),
        before_state={'source_balance': str(src_before), 'destination_balance': str(dst_before)},
        after_state={
            'source_balance': str(source_wallet.available_balance),
            'destination_balance': str(dest_wallet.available_balance),
            'destination_group_id': str(destination_group.id),
            'amount': str(amount),
            'out_ref': out_ref,
            'in_ref': in_ref,
        },
    )
    return out_tx, in_tx


@transaction.atomic
def set_contribution_approval_required(*, group, actor, required: bool):
    """Allow Group Owner/Admin to enable or disable contribution approval for a group."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    limit, _ = SpendingLimit.objects.get_or_create(group=group)
    prev = limit.require_contribution_approval
    limit.require_contribution_approval = bool(required)
    limit.updated_by = actor
    limit.save(update_fields=['require_contribution_approval', 'updated_by', 'updated_at'])

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='CONTRIBUTION_APPROVAL_SETTING_UPDATED',
        target_model='SpendingLimit',
        target_id=str(limit.id),
        before_state={'require_contribution_approval': prev},
        after_state={'require_contribution_approval': limit.require_contribution_approval},
    )
    return limit


def _emit_limit_warnings(*, group, user, warnings, currency):
    """Emit SPENDING_LIMIT_WARNING notifications for caps reaching >=80% utilization."""
    if not warnings:
        return
    admin_ids = list(
        GroupMembership.objects.filter(
            group=group,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
            status=GroupMembership.Status.ACTIVE,
        ).values_list('user_id', flat=True)
    )
    recipients = list(dict.fromkeys([user.id, *admin_ids]))
    for label, spent_after, cap_amount in warnings:
        pct = int((spent_after / cap_amount) * 100) if cap_amount > 0 else 100
        for uid in recipients:
            Notification.objects.create(
                recipient_id=uid,
                group=group,
                notification_type=Notification.NotificationType.LIMIT_WARNING,
                title=f'Spending Limit Warning: {label} ({pct}%)',
                message=(
                    f'{group.name} {label.lower()} usage reached {spent_after:.2f} / '
                    f'{cap_amount:.2f} {currency} ({pct}%).'
                ),
                action_url=f'/group-admin/?group={group.id}',
            )


def _check_outbound_payment_eligibility(*, group, user, membership, wallet, amount):
    """
    Validate group/wallet status, member payment permissions, all SpendingLimit
    caps (single, daily, weekly, monthly), individual member monthly limit, and
    available wallet balance for both one-off and recurring demo payments.
    Returns `(limit, threshold_warnings)` where `threshold_warnings` lists caps >= 80%.
    """
    if group.status != Group.Status.ACTIVE:
        raise ValidationError('Group is not active for outbound payments.')

    if not membership or membership.status != GroupMembership.Status.ACTIVE or membership.role not in {
        GroupMembership.Role.OWNER,
        GroupMembership.Role.ADMIN,
        GroupMembership.Role.MEMBER,
    }:
        raise PermissionDenied('User does not have active payment permissions in this group.')

    if not membership.can_make_payments:
        raise PermissionDenied('Your payment access has been disabled by the Group Administrator.')

    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Outbound payments are disabled while wallet is not active.')

    limit = SpendingLimit.objects.filter(group=group).first()
    active_payment_statuses = [
        PaymentRequest.Status.PENDING_GROUP_APPROVAL,
        PaymentRequest.Status.PENDING_PLATFORM_REVIEW,
        PaymentRequest.Status.APPROVED,
        PaymentRequest.Status.PROCESSING,
        PaymentRequest.Status.SETTLED,
    ]
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    warnings = []
    warn_ratio = Decimal('0.80')

    if limit:
        if membership.role == GroupMembership.Role.MEMBER and not limit.member_payments_enabled:
            raise PermissionDenied('Member payments are disabled by the Group Administrator.')

        if amount > limit.single_transaction_max:
            raise ValidationError('Amount exceeds single transaction maximum limit.')

        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        daily_spent = (
            PaymentRequest.objects.filter(
                group=group,
                status__in=active_payment_statuses,
                created_at__gte=today_start,
                settlement_transaction__reversal_entry__isnull=True,
            ).aggregate(total=Sum('amount'))['total']
            or Decimal('0.0000')
        )
        if daily_spent + amount > limit.daily_payout_cap:
            raise ValidationError('Payment would exceed daily group payout cap.')
        if (daily_spent + amount) >= (limit.daily_payout_cap * warn_ratio):
            warnings.append(('Daily Group Cap', daily_spent + amount, limit.daily_payout_cap))

        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        weekly_spent = (
            PaymentRequest.objects.filter(
                group=group,
                status__in=active_payment_statuses,
                created_at__gte=week_start,
                settlement_transaction__reversal_entry__isnull=True,
            ).aggregate(total=Sum('amount'))['total']
            or Decimal('0.0000')
        )
        if weekly_spent + amount > limit.weekly_payout_cap:
            raise ValidationError('Payment would exceed weekly group payout cap.')
        if (weekly_spent + amount) >= (limit.weekly_payout_cap * warn_ratio):
            warnings.append(('Weekly Group Cap', weekly_spent + amount, limit.weekly_payout_cap))

        monthly_spent = (
            PaymentRequest.objects.filter(
                group=group,
                status__in=active_payment_statuses,
                created_at__gte=month_start,
                settlement_transaction__reversal_entry__isnull=True,
            ).aggregate(total=Sum('amount'))['total']
            or Decimal('0.0000')
        )
        if monthly_spent + amount > limit.monthly_payout_cap:
            raise ValidationError('Payment would exceed monthly group payout cap.')
        if (monthly_spent + amount) >= (limit.monthly_payout_cap * warn_ratio):
            warnings.append(('Monthly Group Cap', monthly_spent + amount, limit.monthly_payout_cap))

    if membership.individual_spending_limit is not None:
        member_monthly_spent = (
            PaymentRequest.objects.filter(
                group=group,
                requested_by=user,
                status__in=active_payment_statuses,
                created_at__gte=month_start,
                settlement_transaction__reversal_entry__isnull=True,
            ).aggregate(total=Sum('amount'))['total']
            or Decimal('0.0000')
        )
        if member_monthly_spent + amount > membership.individual_spending_limit:
            raise ValidationError(
                'Payment exceeds your individual member spending limit.'
            )
        if (
            membership.individual_spending_limit > Decimal('0.0000')
            and (member_monthly_spent + amount) >= (membership.individual_spending_limit * warn_ratio)
        ):
            warnings.append(
                (
                    f'Individual Limit ({user.email})',
                    member_monthly_spent + amount,
                    membership.individual_spending_limit,
                )
            )

    if wallet.available_balance < amount:
        raise InsufficientFundsError('Insufficient available group wallet balance.')

    return limit, warnings


def _record_payment_failure_notifications(*, group, user, recipient_name, amount, error_msg):
    """Persist PAYMENT_FAILED (and LIMIT_WARNING if applicable) notifications after failed attempt."""
    is_active_member = GroupMembership.objects.filter(
        group=group, user=user, status=GroupMembership.Status.ACTIVE
    ).exists()
    if not is_active_member:
        return
    Notification.objects.create(
        recipient=user,
        group=group,
        notification_type=Notification.NotificationType.PAYMENT_FAILED,
        title=f'Payment Failed in {group.name}',
        message=f'Demo payment of {amount:.2f} {group.currency} to {recipient_name} failed: {error_msg}',
        action_url=f'/payments/?group={group.id}',
    )
    lowered = error_msg.lower()
    if 'limit' in lowered or 'cap' in lowered:
        Notification.objects.create(
            recipient=user,
            group=group,
            notification_type=Notification.NotificationType.LIMIT_WARNING,
            title=f'Spending Limit Reached in {group.name}',
            message=f'Payment to {recipient_name} ({amount:.2f} {group.currency}) was blocked: {error_msg}',
            action_url=f'/group-admin/?group={group.id}',
        )


def submit_payment_request(
    *,
    group,
    user,
    amount,
    recipient_name,
    reason,
    idempotency_key,
    payment_reason=PaymentRequest.PaymentReason.OTHER_EXPENSES,
    payment_date=None,
    request_type=PaymentRequest.RequestType.BANK_PAYOUT,
    recipient_details=None,
    receipt_reference='',
):
    """
    Create a PaymentRequest safely under row-level wallet locking, enforcing
    member permissions, required payment reason, SpendingLimit rules, and balance.
    Emits payment success, pending approval, payment failure, and limit warning notifications.
    """
    idempotency_key = (str(idempotency_key or '')).strip()
    if not idempotency_key:
        raise ValidationError('A valid idempotency key is required for payments.')

    amount = _parse_decimal(amount, field_name='Payment amount')
    try:
        return _submit_payment_request_atomic(
            group=group,
            user=user,
            amount=amount,
            recipient_name=recipient_name,
            reason=reason,
            idempotency_key=idempotency_key,
            payment_reason=payment_reason,
            payment_date=payment_date,
            request_type=request_type,
            recipient_details=recipient_details,
            receipt_reference=receipt_reference,
        )
    except (InsufficientFundsError, ValidationError, PermissionDenied) as exc:
        if amount > Decimal('0.0000'):
            _record_payment_failure_notifications(
                group=group,
                user=user,
                recipient_name=recipient_name,
                amount=amount,
                error_msg=str(exc),
            )
        raise


@transaction.atomic
def _submit_payment_request_atomic(
    *,
    group,
    user,
    amount,
    recipient_name,
    reason,
    idempotency_key,
    payment_reason=PaymentRequest.PaymentReason.OTHER_EXPENSES,
    payment_date=None,
    request_type=PaymentRequest.RequestType.BANK_PAYOUT,
    recipient_details=None,
    receipt_reference='',
):
    if amount <= Decimal('0.0000'):
        raise ValidationError('Payment amount must be positive.')

    if not payment_reason or payment_reason not in PaymentRequest.PaymentReason.values:
        raise ValidationError('A valid payment reason is required for every payment.')

    if payment_date is None:
        payment_date = timezone.localdate()

    membership = _assert_active_contributor(
        group,
        user,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        },
    )

    wallet = GroupWallet.objects.select_for_update().get(group=group)

    existing_req = PaymentRequest.objects.filter(idempotency_key=idempotency_key).first()
    if existing_req:
        if existing_req.group_id != group.id or existing_req.amount != amount:
            raise DuplicateTransactionError(
                'Idempotency key already used for a different payment request.'
            )
        return existing_req

    limit, threshold_warnings = _check_outbound_payment_eligibility(
        group=group,
        user=user,
        membership=membership,
        wallet=wallet,
        amount=amount,
    )

    reason_label = PaymentRequest.PaymentReason(payment_reason).label

    # Move available -> reserved atomically so funds cannot be double-spent
    avail_before = wallet.available_balance
    wallet.available_balance = avail_before - amount
    wallet.reserved_balance = wallet.reserved_balance + amount
    wallet.version += 1
    wallet.save(
        update_fields=['available_balance', 'reserved_balance', 'version', 'updated_at']
    )

    reserve_tx = Transaction.objects.create(
        group=group,
        wallet=wallet,
        initiated_by=user,
        transaction_type=Transaction.TransactionType.RESERVE,
        direction=Transaction.Direction.INTERNAL,
        status=Transaction.Status.RESERVED,
        amount=amount,
        currency=wallet.currency,
        balance_before=avail_before,
        balance_after=wallet.available_balance,
        reference_code=_generate_ref('RES'),
        idempotency_key=f'res:{idempotency_key}',
        counterparty_name=recipient_name,
        reason_label=reason_label,
        description=f'[{reason_label}] Reserved for {recipient_name}: {reason}',
        metadata={
            'payment_reason': payment_reason,
            'payment_date': str(payment_date),
            'demo_money': True,
        },
    )

    auto_approved = bool(limit and amount <= limit.auto_approve_limit)
    settlement_tx = None

    if auto_approved:
        reserved_before = wallet.reserved_balance
        wallet.reserved_balance = reserved_before - amount
        wallet.version += 1
        wallet.save(update_fields=['reserved_balance', 'version', 'updated_at'])

        settlement_tx = Transaction.objects.create(
            group=group,
            wallet=wallet,
            initiated_by=user,
            approved_by=user,
            transaction_type=Transaction.TransactionType.PAYOUT,
            direction=Transaction.Direction.DEBIT,
            status=Transaction.Status.SETTLED,
            amount=amount,
            currency=wallet.currency,
            balance_before=reserved_before,
            balance_after=wallet.reserved_balance,
            reference_code=_generate_ref('PAY'),
            idempotency_key=f'pay:{idempotency_key}',
            counterparty_name=recipient_name,
            reason_label=reason_label,
            description=f'[{reason_label}] Demo payment to {recipient_name}: {reason}',
            metadata={
                'payment_reason': payment_reason,
                'payment_date': str(payment_date),
                'demo_money': True,
            },
            settled_at=timezone.now(),
        )
        req_status = PaymentRequest.Status.SETTLED
        reviewed_at = timezone.now()
        settled_at = timezone.now()
    else:
        req_status = PaymentRequest.Status.PENDING_GROUP_APPROVAL
        reviewed_at = None
        settled_at = None

    pay_req = PaymentRequest.objects.create(
        group=group,
        wallet=wallet,
        requested_by=user,
        reviewed_by=user if auto_approved else None,
        request_type=request_type,
        payment_reason=payment_reason,
        recipient_name=recipient_name,
        recipient_details=recipient_details or {},
        amount=amount,
        currency=wallet.currency,
        reason=reason,
        payment_date=payment_date,
        receipt_reference=receipt_reference,
        status=req_status,
        idempotency_key=idempotency_key,
        reserve_transaction=reserve_tx,
        settlement_transaction=settlement_tx,
        reviewed_at=reviewed_at,
        settled_at=settled_at,
    )

    if auto_approved:
        Notification.objects.create(
            recipient=user,
            group=group,
            notification_type=Notification.NotificationType.PAYMENT_SUCCESS,
            title=f'Payment Succeeded in {group.name}',
            message=f'Demo payment of {amount:.2f} {wallet.currency} to {recipient_name} ({reason_label}) settled.',
            action_url=f'/payments/?group={group.id}',
        )
    else:
        admin_ids = GroupMembership.objects.filter(
            group=group,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
            status=GroupMembership.Status.ACTIVE,
        ).values_list('user_id', flat=True)
        for admin_uid in admin_ids:
            Notification.objects.create(
                recipient_id=admin_uid,
                group=group,
                notification_type=Notification.NotificationType.PAYMENT_REQUEST,
                title=f'Payment Approval Needed in {group.name}',
                message=f'{user.email} requested {amount:.2f} {wallet.currency} to {recipient_name} ({reason_label}).',
                action_url=f'/payments/?group={group.id}',
            )

    _emit_limit_warnings(
        group=group,
        user=user,
        warnings=threshold_warnings,
        currency=wallet.currency,
    )

    AuditLog.objects.create(
        actor=user,
        group=group,
        action='PAYMENT_REQUEST_CREATED',
        target_model='PaymentRequest',
        target_id=str(pay_req.id),
        after_state={'status': req_status, 'amount': str(amount)},
    )
    return pay_req


@transaction.atomic
def approve_payment_request(*, payment_request, reviewer, decision_note=''):
    """Approve a pending PaymentRequest and settle reserved funds atomically."""
    pay_req = PaymentRequest.objects.select_for_update().get(pk=payment_request.pk)
    if pay_req.status != PaymentRequest.Status.PENDING_GROUP_APPROVAL:
        raise ValidationError('Payment request is not awaiting group approval.')

    _assert_active_contributor(
        pay_req.group,
        reviewer,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    limit = SpendingLimit.objects.filter(group=pay_req.group).first()
    if limit and not limit.allow_self_approval and pay_req.requested_by_id == reviewer.id:
        raise PermissionDenied('Self-approval is disabled by group spending policy.')

    wallet = GroupWallet.objects.select_for_update().get(pk=pay_req.wallet_id)
    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Cannot settle payout while wallet is frozen or closed.')
    if wallet.reserved_balance < pay_req.amount:
        raise InsufficientFundsError('Insufficient reserved balance for settlement.')

    reserved_before = wallet.reserved_balance
    wallet.reserved_balance = reserved_before - pay_req.amount
    wallet.version += 1
    wallet.save(update_fields=['reserved_balance', 'version', 'updated_at'])

    settlement_tx = Transaction.objects.create(
        group=pay_req.group,
        wallet=wallet,
        initiated_by=pay_req.requested_by,
        approved_by=reviewer,
        transaction_type=Transaction.TransactionType.PAYOUT,
        direction=Transaction.Direction.DEBIT,
        status=Transaction.Status.SETTLED,
        amount=pay_req.amount,
        currency=wallet.currency,
        balance_before=reserved_before,
        balance_after=wallet.reserved_balance,
        reference_code=_generate_ref('PAY'),
        idempotency_key=f'pay:{pay_req.idempotency_key}',
        counterparty_name=pay_req.recipient_name,
        reason_label=pay_req.get_payment_reason_display(),
        description=f'[{pay_req.get_payment_reason_display()}] Approved payout to {pay_req.recipient_name}: {pay_req.reason}',
        metadata={
            'payment_reason': pay_req.payment_reason,
            'payment_date': str(pay_req.payment_date),
            'demo_money': True,
        },
        settled_at=timezone.now(),
    )

    pay_req.reviewed_by = reviewer
    pay_req.decision_note = decision_note
    pay_req.settlement_transaction = settlement_tx
    pay_req.status = PaymentRequest.Status.SETTLED
    pay_req.reviewed_at = timezone.now()
    pay_req.settled_at = timezone.now()
    pay_req.save()

    Notification.objects.create(
        recipient=pay_req.requested_by,
        group=pay_req.group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'Payment Approved in {pay_req.group.name}',
        message=f'{reviewer.email} approved your payment request of {pay_req.amount:.2f} {wallet.currency} to {pay_req.recipient_name}.',
        action_url=f'/payments/?group={pay_req.group_id}',
    )
    Notification.objects.create(
        recipient=pay_req.requested_by,
        group=pay_req.group,
        notification_type=Notification.NotificationType.PAYMENT_SUCCESS,
        title=f'Payment Succeeded in {pay_req.group.name}',
        message=f'Approved demo payment of {pay_req.amount:.2f} {wallet.currency} to {pay_req.recipient_name} settled ({settlement_tx.reference_code}).',
        action_url=f'/transactions/?group={pay_req.group_id}',
    )

    AuditLog.objects.create(
        actor=reviewer,
        group=pay_req.group,
        action='PAYMENT_REQUEST_APPROVED',
        target_model='PaymentRequest',
        target_id=str(pay_req.id),
        after_state={'status': pay_req.status, 'settlement_tx': str(settlement_tx.id)},
    )
    return pay_req


@transaction.atomic
def reject_payment_request(*, payment_request, reviewer, decision_note=''):
    """Reject a pending PaymentRequest and safely release reserved funds back to available."""
    pay_req = PaymentRequest.objects.select_for_update().get(pk=payment_request.pk)
    if pay_req.status != PaymentRequest.Status.PENDING_GROUP_APPROVAL:
        raise ValidationError('Only pending requests can be rejected.')

    _assert_active_contributor(
        pay_req.group,
        reviewer,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    wallet = GroupWallet.objects.select_for_update().get(pk=pay_req.wallet_id)
    if wallet.reserved_balance < pay_req.amount:
        raise InsufficientFundsError('Reserved balance mismatch while releasing hold.')

    avail_before = wallet.available_balance
    wallet.reserved_balance = wallet.reserved_balance - pay_req.amount
    wallet.available_balance = avail_before + pay_req.amount
    wallet.version += 1
    wallet.save(
        update_fields=['available_balance', 'reserved_balance', 'version', 'updated_at']
    )

    Transaction.objects.create(
        group=pay_req.group,
        wallet=wallet,
        initiated_by=pay_req.requested_by,
        approved_by=reviewer,
        transaction_type=Transaction.TransactionType.RELEASE,
        direction=Transaction.Direction.INTERNAL,
        status=Transaction.Status.SETTLED,
        amount=pay_req.amount,
        currency=wallet.currency,
        balance_before=avail_before,
        balance_after=wallet.available_balance,
        reference_code=_generate_ref('REL'),
        idempotency_key=f'rel:{pay_req.idempotency_key}',
        counterparty_name=f'{pay_req.group.name} (Shared Wallet)',
        reason_label='Reserve Release',
        description=f'Released hold for rejected request to {pay_req.recipient_name}',
        settled_at=timezone.now(),
    )

    pay_req.reviewed_by = reviewer
    pay_req.decision_note = decision_note
    pay_req.status = PaymentRequest.Status.REJECTED
    pay_req.reviewed_at = timezone.now()
    pay_req.save()

    Notification.objects.create(
        recipient=pay_req.requested_by,
        group=pay_req.group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'Payment Request Rejected in {pay_req.group.name}',
        message=f'{reviewer.email} rejected your payment of {pay_req.amount:.2f} {wallet.currency} to {pay_req.recipient_name}; reserved funds were released.',
        action_url=f'/payments/?group={pay_req.group_id}',
    )

    AuditLog.objects.create(
        actor=reviewer,
        group=pay_req.group,
        action='PAYMENT_REQUEST_REJECTED',
        target_model='PaymentRequest',
        target_id=str(pay_req.id),
        after_state={'status': pay_req.status, 'reason': decision_note},
    )
    return pay_req


def _generate_unique_invitation_code():
    for _ in range(10):
        code = generate_invitation_code()
        if not Group.objects.filter(invitation_code=code).exists():
            return code
    raise ValidationError('Unable to generate unique invitation code.')


@transaction.atomic
def create_group_with_wallet(
    *,
    owner,
    name,
    currency='USD',
    description='',
    target_amount=Decimal('0.0000'),
    max_members=10,
    auto_approve_limit=Decimal('50.0000'),
    daily_payout_cap=Decimal('2500.0000'),
):
    """Atomically create a Group, GroupWallet, SpendingLimit, OWNER membership, and AuditLog."""
    max_members = int(max_members)
    if max_members < 2 or max_members > 10:
        raise ValidationError('Group capacity must be between 2 and 10 members.')
    currency = (currency or 'USD').strip().upper()
    if currency not in CurrencyChoices.values:
        raise ValidationError('Unsupported currency code.')
    target_val = _parse_decimal(target_amount or '0', field_name='Target amount', allow_zero=True)
    auto_approve_val = _parse_decimal(
        auto_approve_limit if auto_approve_limit is not None else '50',
        field_name='Auto-approve limit',
        allow_zero=True,
    )
    daily_cap_val = _parse_decimal(
        daily_payout_cap if daily_payout_cap is not None else '2500',
        field_name='Daily payout cap',
    )

    base_slug = slugify(name)[:110] or 'group'
    slug = f'{base_slug}-{uuid.uuid4().hex[:6]}'
    invitation_code = _generate_unique_invitation_code()

    group = Group.objects.create(
        name=name.strip(),
        slug=slug,
        description=description.strip(),
        currency=currency,
        target_amount=target_val,
        max_members=max_members,
        invitation_code=invitation_code,
        status=Group.Status.ACTIVE,
        owner=owner,
    )
    wallet = GroupWallet.objects.create(
        group=group,
        currency=currency,
    )
    SpendingLimit.objects.create(
        group=group,
        auto_approve_limit=auto_approve_val,
        daily_payout_cap=daily_cap_val,
        updated_by=owner,
    )
    GroupMembership.objects.create(
        group=group,
        user=owner,
        role=GroupMembership.Role.OWNER,
        status=GroupMembership.Status.ACTIVE,
    )
    AuditLog.objects.create(
        actor=owner,
        group=group,
        action='GROUP_CREATED',
        target_model='Group',
        target_id=str(group.id),
        after_state={
            'name': group.name,
            'currency': currency,
            'max_members': max_members,
            'invitation_code': invitation_code,
            'wallet_id': str(wallet.id),
        },
    )
    return group


@transaction.atomic
def invite_member_to_group(*, group, invited_by, invited_email, assigned_role=GroupMembership.Role.MEMBER):
    """Create a token-secured GroupInvitation with role, status, and capacity validation."""
    _assert_active_contributor(
        group,
        invited_by,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    if group.status != Group.Status.ACTIVE:
        raise ValidationError('Cannot send invitations for a non-active group.')
    invited_email = invited_email.strip().lower()
    if assigned_role not in {
        GroupMembership.Role.ADMIN,
        GroupMembership.Role.MEMBER,
        GroupMembership.Role.VIEWER,
    }:
        raise ValidationError('Invalid role for invitation.')

    if GroupMembership.objects.filter(
        group=group,
        user__email__iexact=invited_email,
        status=GroupMembership.Status.ACTIVE,
    ).exists():
        raise ValidationError('This user is already an active member of the group.')

    active_count = GroupMembership.objects.filter(
        group=group,
        status=GroupMembership.Status.ACTIVE,
    ).count()
    if active_count >= group.max_members:
        raise ValidationError(
            f'This group has reached its maximum capacity of {group.max_members} members.'
        )

    if assigned_role == GroupMembership.Role.ADMIN and GroupMembership.objects.filter(
        group=group,
        role=GroupMembership.Role.ADMIN,
        status=GroupMembership.Status.ACTIVE,
    ).exists():
        raise ValidationError('This group already has an active Group Administrator.')

    # Revoke any stale pending invite for the same email to issue a fresh token
    GroupInvitation.objects.filter(
        group=group,
        invited_email__iexact=invited_email,
        status=GroupInvitation.Status.PENDING,
    ).update(status=GroupInvitation.Status.REVOKED)

    invitation = GroupInvitation.objects.create(
        group=group,
        invited_by=invited_by,
        invited_email=invited_email,
        assigned_role=assigned_role,
        token=secrets.token_urlsafe(32),
        expires_at=timezone.now() + timedelta(days=7),
    )

    existing_user = User.objects.filter(email__iexact=invited_email).first()
    if existing_user:
        Notification.objects.create(
            recipient=existing_user,
            group=group,
            notification_type=Notification.NotificationType.INVITE,
            title=f'Invitation to {group.name}',
            message=f'{invited_by.email} invited you to join {group.name} as {assigned_role}.',
            action_url=f'/invite/{invitation.token}/',
        )

    AuditLog.objects.create(
        actor=invited_by,
        group=group,
        action='GROUP_INVITE_SENT',
        target_model='GroupInvitation',
        target_id=str(invitation.id),
        after_state={'invited_email': invited_email, 'role': assigned_role},
    )
    return invitation


@transaction.atomic
def revoke_group_invitation(*, group, actor, invitation):
    """Revoke a PENDING GroupInvitation so its link can no longer admit members."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    inv = GroupInvitation.objects.select_for_update().get(pk=invitation.pk)
    if inv.group_id != group.id:
        raise ValidationError('Invitation does not belong to this group.')
    if inv.status != GroupInvitation.Status.PENDING:
        raise ValidationError('Only pending invitations can be revoked.')

    inv.status = GroupInvitation.Status.REVOKED
    inv.responded_at = timezone.now()
    inv.save(update_fields=['status', 'responded_at'])

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='INVITATION_REVOKED',
        target_model='GroupInvitation',
        target_id=str(inv.id),
        after_state={'invited_email': inv.invited_email, 'status': inv.status},
    )
    return inv


def revoke_other_user_sessions(*, user, current_session_key=None, actor=None):
    """Invalidate all active database-backed sessions for user except current_session_key."""
    from django.contrib.sessions.models import Session

    revoked_keys = []
    target_uid = str(user.pk)
    now = timezone.now()
    for sess in Session.objects.filter(expire_date__gt=now).iterator():
        if current_session_key and sess.session_key == current_session_key:
            continue
        try:
            decoded = sess.get_decoded()
        except Exception:
            continue
        if str(decoded.get('_auth_user_id', '')) == target_uid:
            revoked_keys.append(sess.session_key)

    revoked_count = 0
    if revoked_keys:
        revoked_count, _ = Session.objects.filter(session_key__in=revoked_keys).delete()

    AuditLog.objects.create(
        actor=actor or user,
        action='OTHER_SESSIONS_REVOKED',
        target_model='User',
        target_id=target_uid,
        after_state={'revoked_count': revoked_count},
    )
    return revoked_count


@transaction.atomic
def join_group_by_code(*, invitation_code, user):
    """Join an active Group using its unique invitation code, enforcing 10-20 member capacity."""
    code = (invitation_code or '').strip().upper()
    if not code:
        raise ValidationError('Please enter an invitation code.')

    group = Group.objects.select_for_update().filter(invitation_code=code).first()
    if not group:
        raise ValidationError('No group found with that invitation code.')
    if group.status != Group.Status.ACTIVE:
        raise ValidationError('This group is not currently accepting new members.')

    existing = GroupMembership.objects.filter(group=group, user=user).first()
    if existing:
        if existing.status == GroupMembership.Status.ACTIVE:
            raise ValidationError('You are already an active member of this group.')
        if existing.status == GroupMembership.Status.SUSPENDED:
            raise PermissionDenied('Your membership in this group was suspended by an administrator.')

    active_count = GroupMembership.objects.filter(
        group=group,
        status=GroupMembership.Status.ACTIVE,
    ).count()
    if active_count >= group.max_members:
        raise ValidationError(
            f'This group has reached its maximum capacity of {group.max_members} members.'
        )

    if existing:
        existing.role = GroupMembership.Role.MEMBER
        existing.status = GroupMembership.Status.ACTIVE
        existing.save(update_fields=['role', 'status', 'updated_at'])
        membership = existing
    else:
        membership = GroupMembership.objects.create(
            group=group,
            user=user,
            role=GroupMembership.Role.MEMBER,
            status=GroupMembership.Status.ACTIVE,
        )

    Notification.objects.create(
        recipient=group.owner,
        group=group,
        notification_type=Notification.NotificationType.INVITE,
        title=f'New member joined {group.name}',
        message=f'{user.email} joined using invitation code {code}.',
        action_url=f'/group/?group={group.id}',
    )
    AuditLog.objects.create(
        actor=user,
        group=group,
        action='GROUP_JOINED_BY_CODE',
        target_model='GroupMembership',
        target_id=str(membership.id),
        after_state={'invitation_code': code, 'role': membership.role},
    )
    return membership


@transaction.atomic
def regenerate_invitation_code(*, group, actor):
    """Issue a new unique invitation code for a group (OWNER or ADMIN only)."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    old_code = locked_group.invitation_code
    locked_group.invitation_code = _generate_unique_invitation_code()
    locked_group.save(update_fields=['invitation_code', 'updated_at'])

    AuditLog.objects.create(
        actor=actor,
        group=locked_group,
        action='GROUP_INVITE_CODE_REGENERATED',
        target_model='Group',
        target_id=str(locked_group.id),
        before_state={'invitation_code': old_code},
        after_state={'invitation_code': locked_group.invitation_code},
    )
    return locked_group.invitation_code


@transaction.atomic
def assign_group_admin(*, group, actor, target_membership):
    """
    Assign the single designated Group Administrator (ADMIN) for a group.
    Only the Group Owner can assign/transfer the ADMIN role; any prior active ADMIN
    is atomically demoted to MEMBER so exactly one ADMIN exists.
    """
    _assert_active_contributor(group, actor, {GroupMembership.Role.OWNER})
    if target_membership.group_id != group.id or target_membership.status != GroupMembership.Status.ACTIVE:
        raise ValidationError('Target user must be an active member of this group.')
    if target_membership.role == GroupMembership.Role.OWNER:
        raise ValidationError('Group Owner already holds full administrative authority.')

    Group.objects.select_for_update().get(pk=group.pk)

    # Demote any existing active ADMIN back to MEMBER before promoting the new ADMIN
    GroupMembership.objects.filter(
        group=group,
        role=GroupMembership.Role.ADMIN,
        status=GroupMembership.Status.ACTIVE,
    ).exclude(pk=target_membership.pk).update(role=GroupMembership.Role.MEMBER)

    prev_role = target_membership.role
    target_membership.role = GroupMembership.Role.ADMIN
    target_membership.save(update_fields=['role', 'updated_at'])

    Notification.objects.create(
        recipient=target_membership.user,
        group=group,
        notification_type=Notification.NotificationType.APPROVAL,
        title=f'Assigned as Group Administrator in {group.name}',
        message=f'{actor.email} assigned you as the Group Administrator for {group.name}.',
        action_url=f'/group/?group={group.id}',
    )
    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='GROUP_ADMIN_ASSIGNED',
        target_model='GroupMembership',
        target_id=str(target_membership.id),
        before_state={'role': prev_role},
        after_state={'role': GroupMembership.Role.ADMIN, 'admin_user': target_membership.user.email},
    )
    return target_membership


@transaction.atomic
def update_member_role(*, group, actor, target_membership, new_role):
    """Update a group member's role enforcing OWNER/ADMIN permissions and single-ADMIN rule."""
    actor_membership = _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    if target_membership.group_id != group.id or target_membership.status != GroupMembership.Status.ACTIVE:
        raise ValidationError('Target user must be an active member of this group.')
    if target_membership.role == GroupMembership.Role.OWNER:
        raise PermissionDenied('Cannot change the role of the Group Owner.')
    if new_role not in {
        GroupMembership.Role.ADMIN,
        GroupMembership.Role.MEMBER,
        GroupMembership.Role.VIEWER,
    }:
        raise ValidationError('Invalid target role.')

    if new_role == GroupMembership.Role.ADMIN:
        return assign_group_admin(group=group, actor=actor, target_membership=target_membership)

    if target_membership.role == GroupMembership.Role.ADMIN and actor_membership.role != GroupMembership.Role.OWNER:
        raise PermissionDenied('Only the Group Owner can change the Group Administrator role.')

    prev_role = target_membership.role
    target_membership.role = new_role
    target_membership.save(update_fields=['role', 'updated_at'])

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='GROUP_MEMBER_ROLE_UPDATED',
        target_model='GroupMembership',
        target_id=str(target_membership.id),
        before_state={'role': prev_role},
        after_state={'role': new_role, 'member': target_membership.user.email},
    )
    return target_membership


@transaction.atomic
def remove_group_member(*, group, actor, target_membership):
    """Remove/suspend a member from a group respecting RBAC hierarchy."""
    actor_membership = _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    if target_membership.group_id != group.id or target_membership.status != GroupMembership.Status.ACTIVE:
        raise ValidationError('Member is not active in this group.')
    if target_membership.role == GroupMembership.Role.OWNER:
        raise PermissionDenied('Group Owner cannot be removed from the group.')
    if target_membership.role == GroupMembership.Role.ADMIN and actor_membership.role != GroupMembership.Role.OWNER:
        raise PermissionDenied('Only the Group Owner can remove the Group Administrator.')

    target_membership.status = GroupMembership.Status.SUSPENDED
    target_membership.save(update_fields=['status', 'updated_at'])

    # Revoke any pending invitations for the suspended member so stale links cannot re-admit them.
    GroupInvitation.objects.filter(
        group=group,
        invited_email__iexact=target_membership.user.email,
        status=GroupInvitation.Status.PENDING,
    ).update(status=GroupInvitation.Status.REVOKED, responded_at=timezone.now())

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='GROUP_MEMBER_REMOVED',
        target_model='GroupMembership',
        target_id=str(target_membership.id),
        after_state={'removed_user': target_membership.user.email, 'prev_role': target_membership.role},
    )
    return target_membership


@transaction.atomic
def accept_group_invitation(*, token, user):
    """Accept a valid pending GroupInvitation and create/reactivate GroupMembership within capacity."""
    invitation = GroupInvitation.objects.select_for_update().filter(token=token).first()
    if not invitation:
        raise ValidationError('Invitation link is invalid.')
    if invitation.status != GroupInvitation.Status.PENDING:
        raise ValidationError('This invitation has already been used or revoked.')
    if invitation.expires_at < timezone.now():
        invitation.status = GroupInvitation.Status.EXPIRED
        invitation.save(update_fields=['status'])
        raise ValidationError('This invitation link has expired.')
    if invitation.invited_email.lower() != user.email.lower():
        raise PermissionDenied('This invitation was issued for a different email address.')

    locked_group = Group.objects.select_for_update().get(pk=invitation.group_id)
    active_count = GroupMembership.objects.filter(
        group=locked_group,
        status=GroupMembership.Status.ACTIVE,
    ).count()
    existing = GroupMembership.objects.filter(group=locked_group, user=user).first()
    if (
        existing
        and existing.status == GroupMembership.Status.SUSPENDED
        and invitation.created_at < existing.updated_at
    ):
        raise PermissionDenied('Your membership in this group was suspended by an administrator.')
    if (not existing or existing.status != GroupMembership.Status.ACTIVE) and active_count >= locked_group.max_members:
        raise ValidationError(
            f'This group has reached its maximum capacity of {locked_group.max_members} members.'
        )

    if invitation.assigned_role == GroupMembership.Role.ADMIN:
        has_admin = GroupMembership.objects.filter(
            group=locked_group,
            role=GroupMembership.Role.ADMIN,
            status=GroupMembership.Status.ACTIVE,
        ).exclude(user=user).exists()
        if has_admin:
            raise ValidationError('This group already has an active Group Administrator.')

    membership, created = GroupMembership.objects.get_or_create(
        group=locked_group,
        user=user,
        defaults={
            'role': invitation.assigned_role,
            'status': GroupMembership.Status.ACTIVE,
        },
    )
    if not created:
        membership.role = invitation.assigned_role
        membership.status = GroupMembership.Status.ACTIVE
        membership.save(update_fields=['role', 'status', 'updated_at'])

    invitation.status = GroupInvitation.Status.ACCEPTED
    invitation.accepted_by = user
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=['status', 'accepted_by', 'responded_at'])

    Notification.objects.create(
        recipient=locked_group.owner,
        group=locked_group,
        notification_type=Notification.NotificationType.INVITE,
        title=f'Invitation Accepted in {locked_group.name}',
        message=f'{user.email} accepted the invitation and joined as {membership.role}.',
        action_url=f'/group/?group={locked_group.id}',
    )
    AuditLog.objects.create(
        actor=user,
        group=locked_group,
        action='GROUP_INVITE_ACCEPTED',
        target_model='GroupMembership',
        target_id=str(membership.id),
        after_state={'role': membership.role},
    )
    return membership


@transaction.atomic
def update_group_spending_limit(
    *,
    group,
    actor,
    auto_approve_limit,
    single_transaction_max,
    daily_payout_cap,
    monthly_payout_cap,
    weekly_payout_cap=None,
    required_admin_approvals=1,
    allow_self_approval=False,
    member_payments_enabled=None,
    require_contribution_approval=None,
):
    """Update a group's SpendingLimit rules (OWNER or ADMIN only)."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    limit, _ = SpendingLimit.objects.get_or_create(group=group)
    limit.auto_approve_limit = _parse_decimal(
        auto_approve_limit, field_name='Auto-approve limit', allow_zero=True
    )
    limit.single_transaction_max = _parse_decimal(
        single_transaction_max, field_name='Single transaction max'
    )
    limit.daily_payout_cap = _parse_decimal(daily_payout_cap, field_name='Daily payout cap')
    if weekly_payout_cap is not None:
        limit.weekly_payout_cap = _parse_decimal(
            weekly_payout_cap, field_name='Weekly payout cap'
        )
    limit.monthly_payout_cap = _parse_decimal(monthly_payout_cap, field_name='Monthly payout cap')
    try:
        req_approvals = int(required_admin_approvals)
    except (TypeError, ValueError) as exc:
        raise ValidationError('Required admin approvals must be an integer.') from exc
    if req_approvals < 1:
        raise ValidationError('Required admin approvals must be at least 1.')
    limit.required_admin_approvals = req_approvals
    limit.allow_self_approval = bool(allow_self_approval)
    if member_payments_enabled is not None:
        limit.member_payments_enabled = bool(member_payments_enabled)
    if require_contribution_approval is not None:
        limit.require_contribution_approval = bool(require_contribution_approval)
    limit.updated_by = actor
    limit.save()

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='SPENDING_LIMIT_UPDATED',
        target_model='SpendingLimit',
        target_id=str(limit.id),
        after_state={
            'auto_approve_limit': str(limit.auto_approve_limit),
            'daily_payout_cap': str(limit.daily_payout_cap),
            'weekly_payout_cap': str(limit.weekly_payout_cap),
            'monthly_payout_cap': str(limit.monthly_payout_cap),
            'member_payments_enabled': limit.member_payments_enabled,
            'require_contribution_approval': limit.require_contribution_approval,
            'allow_self_approval': limit.allow_self_approval,
        },
    )
    return limit


@transaction.atomic
def set_member_payment_controls(
    *,
    group,
    actor,
    target_membership,
    individual_spending_limit=None,
    can_make_payments=True,
):
    """Set individual member spending limit and payment toggle (OWNER or ADMIN only)."""
    actor_membership = _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    if target_membership.group_id != group.id or target_membership.status != GroupMembership.Status.ACTIVE:
        raise ValidationError('Target user must be an active member of this group.')
    if target_membership.role == GroupMembership.Role.OWNER and actor_membership.role != GroupMembership.Role.OWNER:
        raise PermissionDenied('Group Admins cannot restrict the Group Owner.')

    parsed_limit = None
    if individual_spending_limit not in (None, ''):
        parsed_limit = _parse_decimal(
            individual_spending_limit,
            field_name='Individual spending limit',
            allow_zero=True,
        )

    target_membership.individual_spending_limit = parsed_limit
    target_membership.can_make_payments = bool(can_make_payments)
    target_membership.save(
        update_fields=['individual_spending_limit', 'can_make_payments', 'updated_at']
    )

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='MEMBER_PAYMENT_CONTROLS_UPDATED',
        target_model='GroupMembership',
        target_id=str(target_membership.id),
        after_state={
            'member': target_membership.user.email,
            'individual_spending_limit': str(parsed_limit) if parsed_limit is not None else None,
            'can_make_payments': target_membership.can_make_payments,
        },
    )
    return target_membership


@transaction.atomic
def toggle_group_wallet_freeze(*, group, actor, reason=''):
    """Allow Group Owner/Admin to freeze or unfreeze their own group's transactions."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    locked_wallet = GroupWallet.objects.select_for_update().get(group=group)
    prev_status = locked_wallet.status

    if prev_status == GroupWallet.Status.FROZEN:
        if locked_wallet.frozen_by_platform:
            raise PermissionDenied(
                'This wallet was frozen by Platform Compliance and can only be unfrozen by a Platform Admin.'
            )
        locked_wallet.status = GroupWallet.Status.ACTIVE
        action = 'GROUP_TRANSACTIONS_UNFROZEN'
    elif prev_status == GroupWallet.Status.ACTIVE:
        locked_wallet.status = GroupWallet.Status.FROZEN
        locked_wallet.frozen_by_platform = False
        action = 'GROUP_TRANSACTIONS_FROZEN'
    else:
        raise ValidationError('Closed wallets cannot be frozen or unfrozen.')

    locked_wallet.version += 1
    locked_wallet.save(
        update_fields=['status', 'frozen_by_platform', 'version', 'updated_at']
    )

    AuditLog.objects.create(
        actor=actor,
        group=group,
        action=action,
        target_model='GroupWallet',
        target_id=str(locked_wallet.id),
        before_state={'status': prev_status},
        after_state={'status': locked_wallet.status, 'reason': reason},
    )
    return locked_wallet


def get_group_member_spending(*, group, actor):
    """Return daily, weekly, monthly, and total spending breakdown per active member (OWNER/ADMIN only)."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    now = timezone.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    active_statuses = [
        PaymentRequest.Status.PENDING_GROUP_APPROVAL,
        PaymentRequest.Status.PENDING_PLATFORM_REVIEW,
        PaymentRequest.Status.APPROVED,
        PaymentRequest.Status.PROCESSING,
        PaymentRequest.Status.SETTLED,
    ]
    roster = list(
        GroupMembership.objects.filter(group=group, status=GroupMembership.Status.ACTIVE)
        .select_related('user', 'user__profile')
        .order_by('joined_at')
    )

    # Single aggregate query across all group members instead of per-member queries.
    agg_rows = (
        PaymentRequest.objects.filter(
            group=group,
            status__in=active_statuses,
            settlement_transaction__reversal_entry__isnull=True,
        )
        .values('requested_by_id')
        .annotate(
            daily_spent=Coalesce(
                Sum('amount', filter=Q(created_at__gte=today_start)), Decimal('0.0000')
            ),
            weekly_spent=Coalesce(
                Sum('amount', filter=Q(created_at__gte=week_start)), Decimal('0.0000')
            ),
            monthly_spent=Coalesce(
                Sum('amount', filter=Q(created_at__gte=month_start)), Decimal('0.0000')
            ),
            total_spent=Coalesce(Sum('amount'), Decimal('0.0000')),
            request_count=Count('id'),
        )
    )
    by_user = {r['requested_by_id']: r for r in agg_rows}

    rows = []
    for m in roster:
        stats = by_user.get(m.user_id) or {}
        rows.append(
            {
                'membership': m,
                'daily_spent': stats.get('daily_spent', Decimal('0.0000')),
                'weekly_spent': stats.get('weekly_spent', Decimal('0.0000')),
                'monthly_spent': stats.get('monthly_spent', Decimal('0.0000')),
                'total_spent': stats.get('total_spent', Decimal('0.0000')),
                'request_count': stats.get('request_count', 0),
            }
        )
    return rows


@transaction.atomic
def toggle_wallet_freeze(*, wallet, admin_user, reason=''):
    """Freeze or unfreeze a GroupWallet (authorized Platform Admin only)."""
    if not (
        admin_user.is_superuser
        or admin_user.is_staff
        or admin_user.platform_role
        in {User.PlatformRole.PLATFORM_ADMIN, User.PlatformRole.SUPER_ADMIN}
    ):
        raise PermissionDenied('Platform Admin privileges required to freeze or unfreeze wallets.')

    locked_wallet = GroupWallet.objects.select_for_update().get(pk=wallet.pk)
    prev_status = locked_wallet.status
    if prev_status == GroupWallet.Status.FROZEN:
        locked_wallet.status = GroupWallet.Status.ACTIVE
        locked_wallet.frozen_by_platform = False
        action = 'WALLET_UNFROZEN'
    else:
        locked_wallet.status = GroupWallet.Status.FROZEN
        locked_wallet.frozen_by_platform = True
        action = 'WALLET_FROZEN'
    locked_wallet.version += 1
    locked_wallet.save(
        update_fields=['status', 'frozen_by_platform', 'version', 'updated_at']
    )

    AuditLog.objects.create(
        actor=admin_user,
        group=locked_wallet.group,
        action=action,
        target_model='GroupWallet',
        target_id=str(locked_wallet.id),
        before_state={'status': prev_status},
        after_state={'status': locked_wallet.status, 'reason': reason},
    )
    return locked_wallet


def get_group_wallet_summary(*, group, user):
    """
    Compute all Shared Wallet balances and transaction summary metrics securely on the backend.
    Accessible only to active members of the group (OWNER, ADMIN, MEMBER, VIEWER).
    """
    membership = _assert_active_contributor(
        group,
        user,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
            GroupMembership.Role.VIEWER,
        },
    )
    wallet = GroupWallet.objects.get(group=group)

    deposit_agg = Transaction.objects.filter(
        group=group,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        status=Transaction.Status.SETTLED,
    ).aggregate(total=Sum('amount'), count=Count('id'))

    expense_agg = Transaction.objects.filter(
        group=group,
        transaction_type__in=[
            Transaction.TransactionType.PAYOUT,
            Transaction.TransactionType.RECURRING_PAYOUT,
            Transaction.TransactionType.FEE,
        ],
        direction=Transaction.Direction.DEBIT,
        status=Transaction.Status.SETTLED,
    ).aggregate(total=Sum('amount'), count=Count('id'))

    pending_deposit_agg = Transaction.objects.filter(
        group=group,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        status=Transaction.Status.PENDING,
    ).aggregate(total=Sum('amount'), count=Count('id'))

    reserved_agg = PaymentRequest.objects.filter(
        group=group,
        status__in=[
            PaymentRequest.Status.PENDING_GROUP_APPROVAL,
            PaymentRequest.Status.PENDING_PLATFORM_REVIEW,
            PaymentRequest.Status.APPROVED,
            PaymentRequest.Status.PROCESSING,
        ],
    ).aggregate(total=Sum('amount'), count=Count('id'))

    total_contributions = deposit_agg['total'] or Decimal('0.0000')
    total_expenses = expense_agg['total'] or Decimal('0.0000')
    available_balance = wallet.available_balance
    reserved_balance = wallet.reserved_balance
    pending_balance = wallet.pending_balance
    wallet_balance = available_balance + reserved_balance

    can_initiate_transactions = membership.role in {
        GroupMembership.Role.OWNER,
        GroupMembership.Role.ADMIN,
        GroupMembership.Role.MEMBER,
    }

    return {
        'group': group,
        'wallet': wallet,
        'membership': membership,
        'can_initiate_transactions': can_initiate_transactions,
        'demo_money_only': True,
        'currency': wallet.currency,
        'wallet_balance': wallet_balance,
        'available_balance': available_balance,
        'reserved_balance': reserved_balance,
        'pending_balance': pending_balance,
        'total_contributions': total_contributions,
        'total_expenses': total_expenses,
        'transaction_summary': {
            'settled_deposits_count': deposit_agg['count'] or 0,
            'settled_deposits_total': total_contributions,
            'settled_expenses_count': expense_agg['count'] or 0,
            'settled_expenses_total': total_expenses,
            'pending_deposits_count': pending_deposit_agg['count'] or 0,
            'pending_deposits_total': pending_deposit_agg['total'] or Decimal('0.0000'),
            'active_reserved_count': reserved_agg['count'] or 0,
            'active_reserved_total': reserved_agg['total'] or Decimal('0.0000'),
            'total_transactions_count': Transaction.objects.filter(group=group).count(),
        },
    }



@transaction.atomic
def reverse_settled_transaction(*, original_tx, actor, reversal_reason, idempotency_key):
    """
    Create an immutable REVERSAL Transaction to correct a completed (SETTLED)
    transaction without mutating or deleting the original ledger record.
    """
    reversal_reason = (reversal_reason or '').strip()
    if not reversal_reason:
        raise ValidationError('A reversal reason is required.')

    idempotency_key = (str(idempotency_key or '')).strip()
    if not idempotency_key:
        raise ValidationError('A valid idempotency key is required for transaction reversals.')

    tx = Transaction.objects.select_for_update().get(pk=original_tx.pk)
    _assert_active_contributor(
        tx.group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )

    if tx.status != Transaction.Status.SETTLED:
        raise ValidationError('Only completed (settled) transactions can be reversed.')
    if tx.transaction_type == Transaction.TransactionType.REVERSAL:
        raise ValidationError('A reversal entry cannot be reversed again.')
    if tx.transaction_type in {
        Transaction.TransactionType.TRANSFER_OUT,
        Transaction.TransactionType.TRANSFER_IN,
    }:
        raise ValidationError(
            'Internal wallet transfers affect two accounts and cannot be reversed on one side; submit a return transfer instead.'
        )
    if tx.direction not in {Transaction.Direction.CREDIT, Transaction.Direction.DEBIT}:
        raise ValidationError('Only credit or debit transactions can be reversed.')

    existing_idem = Transaction.objects.filter(idempotency_key=f'rev:{idempotency_key}').first()
    if existing_idem:
        if existing_idem.reversed_transaction_id != tx.id:
            raise DuplicateTransactionError('Idempotency key already used for a different reversal.')
        return existing_idem

    if Transaction.objects.filter(reversed_transaction=tx).exists():
        raise DuplicateTransactionError('This transaction has already been reversed.')

    wallet = GroupWallet.objects.select_for_update().get(pk=tx.wallet_id)
    if wallet.status != GroupWallet.Status.ACTIVE:
        raise ValidationError('Cannot post reversal while wallet is frozen or closed.')

    balance_before = wallet.available_balance
    if tx.direction == Transaction.Direction.DEBIT:
        # Reversing an expense/payout credits available balance back
        wallet.available_balance = balance_before + tx.amount
        rev_direction = Transaction.Direction.CREDIT
        counterparty = f'{tx.group.name} (Shared Wallet)'
    else:
        # Reversing a deposit debits available balance (if funds are available)
        if balance_before < tx.amount:
            raise InsufficientFundsError(
                'Insufficient available balance to reverse this deposit.'
            )
        wallet.available_balance = balance_before - tx.amount
        rev_direction = Transaction.Direction.DEBIT
        counterparty = tx.initiated_by.email

    wallet.version += 1
    wallet.save(update_fields=['available_balance', 'version', 'updated_at'])

    reversal_tx = Transaction.objects.create(
        group=tx.group,
        wallet=wallet,
        initiated_by=actor,
        approved_by=actor,
        transaction_type=Transaction.TransactionType.REVERSAL,
        direction=rev_direction,
        status=Transaction.Status.SETTLED,
        amount=tx.amount,
        currency=tx.currency,
        balance_before=balance_before,
        balance_after=wallet.available_balance,
        reference_code=_generate_ref('REV'),
        idempotency_key=f'rev:{idempotency_key}',
        counterparty_name=counterparty,
        reason_label='Reversal Correction',
        reversed_transaction=tx,
        description=f'Reversal of {tx.reference_code}: {reversal_reason}',
        metadata={'reversed_tx_id': str(tx.id), 'reversed_ref': tx.reference_code},
        settled_at=timezone.now(),
    )

    Notification.objects.create(
        recipient=tx.initiated_by,
        group=tx.group,
        notification_type=Notification.NotificationType.SYSTEM,
        title=f'Reversal Entry Posted ({tx.reference_code})',
        message=f'{actor.email} posted reversal {reversal_tx.reference_code} for {tx.amount:.2f} {tx.currency}: {reversal_reason}',
        action_url=f'/transactions/?group={tx.group_id}',
    )
    AuditLog.objects.create(
        actor=actor,
        group=tx.group,
        action='TRANSACTION_REVERSED',
        target_model='Transaction',
        target_id=str(reversal_tx.id),
        before_state={'original_tx': str(tx.id), 'balance': str(balance_before)},
        after_state={'reversal_tx': str(reversal_tx.id), 'balance': str(wallet.available_balance)},
    )
    return reversal_tx


def compute_next_recurring_date(current_date, frequency, custom_interval_days=None):
    """Return the next due date after current_date for the configured frequency."""
    if frequency == RecurringPayment.Frequency.WEEKLY:
        return current_date + timedelta(days=7)
    if frequency == RecurringPayment.Frequency.BIWEEKLY:
        return current_date + timedelta(days=14)
    if frequency == RecurringPayment.Frequency.MONTHLY:
        return current_date + relativedelta(months=1)
    if frequency == RecurringPayment.Frequency.QUARTERLY:
        return current_date + relativedelta(months=3)
    if frequency == RecurringPayment.Frequency.CUSTOM:
        if not custom_interval_days or int(custom_interval_days) < 1:
            raise ValidationError('Custom interval requires at least 1 day.')
        return current_date + timedelta(days=int(custom_interval_days))
    raise ValidationError(f'Unsupported recurring frequency: {frequency}')


def _notify_recurring_stakeholders(
    *,
    group,
    creator,
    notification_type,
    title,
    message,
):
    """Send deduplicated in-app notifications to the schedule creator and group admins."""
    admin_ids = list(
        GroupMembership.objects.filter(
            group=group,
            status=GroupMembership.Status.ACTIVE,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
        ).values_list('user_id', flat=True)
    )
    recipient_ids = list(dict.fromkeys([creator.id, *admin_ids]))
    notifications = [
        Notification(
            recipient_id=uid,
            group=group,
            notification_type=notification_type,
            title=title[:150],
            message=message,
            action_url=f'/recurring-payments/?group={group.id}',
        )
        for uid in recipient_ids
    ]
    Notification.objects.bulk_create(notifications)
    return len(notifications)


@transaction.atomic
def create_recurring_payment(
    *,
    group,
    user,
    title,
    recipient_or_rail,
    amount,
    frequency,
    start_date,
    next_run_date=None,
    end_date=None,
    custom_interval_days=None,
    payment_reason=PaymentRequest.PaymentReason.OTHER_EXPENSES,
    description='',
):
    """Create a validated demo RecurringPayment schedule for an authorized group contributor."""
    title = (title or '').strip()
    recipient_or_rail = (recipient_or_rail or '').strip()
    description = (description or '').strip()
    if not title or not recipient_or_rail:
        raise ValidationError('Payment name and recipient are required.')

    amount = _parse_decimal(amount, field_name='Recurring payment amount')

    if payment_reason not in PaymentRequest.PaymentReason.values:
        raise ValidationError('A valid payment reason is required.')

    if frequency not in RecurringPayment.Frequency.values:
        raise ValidationError('Invalid recurring frequency.')

    if frequency == RecurringPayment.Frequency.CUSTOM:
        if not custom_interval_days or int(custom_interval_days) < 1:
            raise ValidationError('Custom frequency requires custom interval days >= 1.')
        custom_interval_days = int(custom_interval_days)
    else:
        custom_interval_days = None

    if start_date is None:
        start_date = timezone.localdate()
    if next_run_date is None:
        next_run_date = start_date

    if end_date and end_date < start_date:
        raise ValidationError('End date cannot be earlier than start date.')
    if next_run_date < start_date:
        raise ValidationError('Next payment date cannot be earlier than start date.')
    if end_date and next_run_date > end_date:
        raise ValidationError('Next payment date cannot be after the end date.')

    membership = _assert_active_contributor(
        group,
        user,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        },
    )
    if not membership.can_make_payments:
        raise PermissionDenied('Your payment access has been disabled by the Group Administrator.')

    rp = RecurringPayment.objects.create(
        group=group,
        created_by=user,
        title=title,
        direction=RecurringPayment.Direction.PAYOUT,
        recipient_or_rail=recipient_or_rail,
        amount=amount,
        currency=group.currency,
        payment_reason=payment_reason,
        description=description or f'Automated demo recurring payment: {title}',
        frequency=frequency,
        custom_interval_days=custom_interval_days,
        start_date=start_date,
        end_date=end_date,
        next_run_date=next_run_date,
        status=RecurringPayment.Status.ACTIVE,
    )

    AuditLog.objects.create(
        actor=user,
        group=group,
        action='RECURRING_PAYMENT_CREATED',
        target_model='RecurringPayment',
        target_id=str(rp.id),
        after_state={
            'title': rp.title,
            'recipient': rp.recipient_or_rail,
            'amount': str(rp.amount),
            'frequency': rp.frequency,
            'custom_interval_days': rp.custom_interval_days,
            'start_date': str(rp.start_date),
            'end_date': str(rp.end_date) if rp.end_date else None,
            'next_run_date': str(rp.next_run_date),
            'demo_money': True,
        },
    )
    return rp


@transaction.atomic
def update_recurring_payment_status(
    *,
    recurring_payment,
    actor,
    action,
    next_run_date=None,
):
    """Pause, resume, or cancel a RecurringPayment schedule with RBAC checks."""
    rp = RecurringPayment.objects.select_for_update().get(pk=recurring_payment.pk)
    membership = GroupMembership.objects.filter(
        group=rp.group,
        user=actor,
        status=GroupMembership.Status.ACTIVE,
    ).first()
    if not membership or membership.role == GroupMembership.Role.VIEWER:
        raise PermissionDenied('Read-only Viewers or non-members cannot manage recurring schedules.')

    is_group_admin = membership.role in {
        GroupMembership.Role.OWNER,
        GroupMembership.Role.ADMIN,
    }
    if rp.created_by_id != actor.id and not is_group_admin:
        raise PermissionDenied('Only the schedule creator or Group Administrator can update this schedule.')

    action = (action or '').lower().strip()
    prev_status = rp.status

    if action == 'pause':
        if rp.status != RecurringPayment.Status.ACTIVE:
            raise ValidationError('Only active recurring schedules can be paused.')
        rp.status = RecurringPayment.Status.PAUSED
    elif action == 'resume':
        if rp.status != RecurringPayment.Status.PAUSED:
            raise ValidationError('Only paused recurring schedules can be resumed.')
        today = timezone.localdate()
        target_next = next_run_date or (rp.next_run_date if rp.next_run_date >= today else today)
        if target_next < rp.start_date:
            raise ValidationError('Next payment date cannot be earlier than start date.')
        if rp.end_date and target_next > rp.end_date:
            raise ValidationError('Cannot resume schedule past its configured end date.')
        rp.next_run_date = target_next
        rp.status = RecurringPayment.Status.ACTIVE
    elif action == 'cancel':
        if rp.status in {
            RecurringPayment.Status.CANCELLED,
            RecurringPayment.Status.COMPLETED,
        }:
            raise ValidationError('Recurring schedule is already closed.')
        rp.status = RecurringPayment.Status.CANCELLED
    else:
        raise ValidationError('Action must be pause, resume, or cancel.')

    rp.save(update_fields=['status', 'next_run_date', 'updated_at'])

    AuditLog.objects.create(
        actor=actor,
        group=rp.group,
        action=f'RECURRING_PAYMENT_{action.upper()}',
        target_model='RecurringPayment',
        target_id=str(rp.id),
        before_state={'status': prev_status},
        after_state={'status': rp.status, 'next_run_date': str(rp.next_run_date)},
    )
    return rp


@transaction.atomic
def execute_recurring_payment(*, recurring_payment_id, as_of_date=None):
    """
    Execute a single due RecurringPayment using demo wallet funds only.
    Guarantees idempotency (no duplicate payments for the same schedule + due date),
    validates wallet balance & member permissions before processing, advances schedule
    dates safely, and notifies users on success or failure.
    """
    as_of_date = as_of_date or timezone.localdate()
    rp = RecurringPayment.objects.select_for_update().select_related('group', 'created_by').get(
        pk=recurring_payment_id
    )

    if rp.status != RecurringPayment.Status.ACTIVE:
        return {'status': 'skipped', 'reason': f'Schedule status is {rp.status}.'}

    due_date = rp.next_run_date
    if due_date > as_of_date:
        return {'status': 'skipped', 'reason': 'Schedule is not due yet.'}

    if due_date < rp.start_date:
        return {'status': 'skipped', 'reason': 'Before start date.'}

    if rp.end_date and due_date > rp.end_date:
        rp.status = RecurringPayment.Status.COMPLETED
        rp.save(update_fields=['status', 'updated_at'])
        return {'status': 'skipped', 'reason': 'Schedule passed end date and was marked completed.'}

    # Duplicate guard: never charge twice for the same schedule + due date
    existing_exec = RecurringPaymentExecution.objects.filter(
        recurring_payment=rp,
        scheduled_for=due_date,
    ).first()
    if existing_exec:
        return {
            'status': 'skipped',
            'reason': 'Duplicate execution prevented for this due date.',
            'execution_id': str(existing_exec.id),
        }

    idem_key = f'rec:{rp.id}:{due_date.isoformat()}'
    wallet = GroupWallet.objects.select_for_update().get(group=rp.group)
    membership = GroupMembership.objects.filter(
        group=rp.group,
        user=rp.created_by,
        status=GroupMembership.Status.ACTIVE,
    ).first()

    # Compute next occurrence date after this cycle
    following_date = compute_next_recurring_date(
        due_date, rp.frequency, rp.custom_interval_days
    )
    next_status = (
        RecurringPayment.Status.COMPLETED
        if (rp.end_date and following_date > rp.end_date)
        else RecurringPayment.Status.ACTIVE
    )

    limit_warnings = []
    try:
        _, limit_warnings = _check_outbound_payment_eligibility(
            group=rp.group,
            user=rp.created_by,
            membership=membership,
            wallet=wallet,
            amount=rp.amount,
        )
    except (PermissionDenied, ValidationError, InsufficientFundsError) as exc:
        failure_reason = str(exc)[:255]
        execution = RecurringPaymentExecution.objects.create(
            recurring_payment=rp,
            scheduled_for=due_date,
            status=RecurringPaymentExecution.Status.FAILED,
            amount=rp.amount,
            currency=wallet.currency,
            idempotency_key=idem_key,
            error_message=failure_reason,
        )
        rp.last_run_at = timezone.now()
        rp.failure_count += 1
        rp.last_failure_reason = failure_reason
        rp.next_run_date = following_date
        rp.status = next_status
        rp.save(
            update_fields=[
                'last_run_at',
                'failure_count',
                'last_failure_reason',
                'next_run_date',
                'status',
                'updated_at',
            ]
        )
        _notify_recurring_stakeholders(
            group=rp.group,
            creator=rp.created_by,
            notification_type=Notification.NotificationType.RECURRING_FAILED,
            title=f'Recurring Demo Payment Failed: {rp.title}',
            message=(
                f'Scheduled demo payment "{rp.title}" ({rp.amount:.2f} {wallet.currency} to '
                f'{rp.recipient_or_rail}) due {due_date} failed: {failure_reason}'
            ),
        )
        lowered = failure_reason.lower()
        if 'limit' in lowered or 'cap' in lowered:
            _notify_recurring_stakeholders(
                group=rp.group,
                creator=rp.created_by,
                notification_type=Notification.NotificationType.LIMIT_WARNING,
                title=f'Recurring Payment Blocked by Limit: {rp.title}',
                message=f'"{rp.title}" ({rp.amount:.2f} {wallet.currency}) exceeded spending limit: {failure_reason}',
            )
        AuditLog.objects.create(
            actor=rp.created_by,
            group=rp.group,
            action='RECURRING_PAYMENT_FAILED',
            target_model='RecurringPaymentExecution',
            target_id=str(execution.id),
            after_state={'scheduled_for': str(due_date), 'reason': failure_reason},
        )
        return {
            'status': 'failed',
            'reason': failure_reason,
            'execution_id': str(execution.id),
        }

    # All balance and permission checks passed — settle demo recurring payment
    balance_before = wallet.available_balance
    wallet.available_balance = balance_before - rp.amount
    wallet.version += 1
    wallet.save(update_fields=['available_balance', 'version', 'updated_at'])

    reason_label = rp.get_payment_reason_display()
    now = timezone.now()
    tx = Transaction.objects.create(
        group=rp.group,
        wallet=wallet,
        initiated_by=rp.created_by,
        approved_by=rp.created_by,
        transaction_type=Transaction.TransactionType.RECURRING_PAYOUT,
        direction=Transaction.Direction.DEBIT,
        status=Transaction.Status.SETTLED,
        amount=rp.amount,
        currency=wallet.currency,
        balance_before=balance_before,
        balance_after=wallet.available_balance,
        reference_code=_generate_ref('REC'),
        idempotency_key=f'tx:{idem_key}',
        counterparty_name=rp.recipient_or_rail,
        reason_label=reason_label,
        description=f'[Recurring: {rp.title}] Demo payment to {rp.recipient_or_rail}: {rp.description or reason_label}'[:255],
        metadata={
            'demo_money': True,
            'recurring_payment_id': str(rp.id),
            'scheduled_for': due_date.isoformat(),
            'frequency': rp.frequency,
        },
        settled_at=now,
    )

    pay_req = PaymentRequest.objects.create(
        group=rp.group,
        wallet=wallet,
        requested_by=rp.created_by,
        reviewed_by=rp.created_by,
        request_type=PaymentRequest.RequestType.BILL_PAY,
        payment_reason=rp.payment_reason,
        recipient_name=rp.recipient_or_rail,
        recipient_details={'recurring_payment_id': str(rp.id), 'demo_money': True},
        amount=rp.amount,
        currency=wallet.currency,
        reason=f'Recurring schedule: {rp.title}'[:255],
        payment_date=due_date,
        status=PaymentRequest.Status.SETTLED,
        idempotency_key=f'payreq:{idem_key}',
        settlement_transaction=tx,
        reviewed_at=now,
        settled_at=now,
    )

    execution = RecurringPaymentExecution.objects.create(
        recurring_payment=rp,
        scheduled_for=due_date,
        status=RecurringPaymentExecution.Status.SUCCESS,
        amount=rp.amount,
        currency=wallet.currency,
        idempotency_key=idem_key,
        transaction=tx,
        payment_request=pay_req,
    )

    rp.last_run_at = now
    rp.failure_count = 0
    rp.last_failure_reason = ''
    rp.next_run_date = following_date
    rp.status = next_status
    rp.save(
        update_fields=[
            'last_run_at',
            'failure_count',
            'last_failure_reason',
            'next_run_date',
            'status',
            'updated_at',
        ]
    )

    _notify_recurring_stakeholders(
        group=rp.group,
        creator=rp.created_by,
        notification_type=Notification.NotificationType.RECURRING_SUCCESS,
        title=f'Recurring Demo Payment Processed: {rp.title}',
        message=(
            f'Demo payment "{rp.title}" ({rp.amount:.2f} {wallet.currency} to '
            f'{rp.recipient_or_rail}) succeeded for {due_date}. Ref: {tx.reference_code}.'
        ),
    )
    _emit_limit_warnings(
        group=rp.group,
        user=rp.created_by,
        warnings=limit_warnings,
        currency=wallet.currency,
    )
    AuditLog.objects.create(
        actor=rp.created_by,
        group=rp.group,
        action='RECURRING_PAYMENT_EXECUTED',
        target_model='RecurringPaymentExecution',
        target_id=str(execution.id),
        before_state={'balance': str(balance_before), 'scheduled_for': str(due_date)},
        after_state={
            'balance': str(wallet.available_balance),
            'tx_ref': tx.reference_code,
            'next_run_date': str(rp.next_run_date),
            'status': rp.status,
            'demo_money': True,
        },
    )
    return {
        'status': 'success',
        'execution_id': str(execution.id),
        'transaction_ref': tx.reference_code,
        'next_run_date': rp.next_run_date.isoformat(),
    }


def send_upcoming_recurring_payment_notifications(*, days_ahead=3, as_of_date=None, group=None):
    """
    Send deduplicated upcoming-payment notifications for ACTIVE schedules due
    within `days_ahead` days (inclusive).
    """
    as_of_date = as_of_date or timezone.localdate()
    cutoff = as_of_date + timedelta(days=days_ahead)

    qs = (
        RecurringPayment.objects.filter(
            status=RecurringPayment.Status.ACTIVE,
            next_run_date__gte=as_of_date,
            next_run_date__lte=cutoff,
        )
        .select_related('group', 'group__wallet', 'created_by')
    )
    if group is not None:
        qs = qs.filter(group=group)

    notified_count = 0
    for rp in qs:
        if rp.last_upcoming_notified_for == rp.next_run_date:
            continue
        if rp.end_date and rp.next_run_date > rp.end_date:
            continue

        wallet_balance = rp.group.wallet.available_balance
        balance_note = (
            'Wallet balance is sufficient.'
            if wallet_balance >= rp.amount
            else f'Warning: current wallet balance ({wallet_balance:.2f} {rp.currency}) is below scheduled amount.'
        )
        _notify_recurring_stakeholders(
            group=rp.group,
            creator=rp.created_by,
            notification_type=Notification.NotificationType.RECURRING_UPCOMING,
            title=f'Upcoming Recurring Demo Payment: {rp.title}',
            message=(
                f'Demo payment "{rp.title}" of {rp.amount:.2f} {rp.currency} to '
                f'{rp.recipient_or_rail} is scheduled for {rp.next_run_date}. {balance_note}'
            ),
        )
        rp.last_upcoming_notified_for = rp.next_run_date
        rp.save(update_fields=['last_upcoming_notified_for', 'updated_at'])
        notified_count += 1

    return {'notified_schedules': notified_count}


def process_due_recurring_payments(*, as_of_date=None, group=None, notify_upcoming_days=3):
    """
    Run the recurring payment scheduler cycle: notify upcoming payments and
    execute all ACTIVE schedules where next_run_date <= as_of_date.
    """
    as_of_date = as_of_date or timezone.localdate()
    upcoming_summary = send_upcoming_recurring_payment_notifications(
        days_ahead=notify_upcoming_days,
        as_of_date=as_of_date,
        group=group,
    )

    due_qs = RecurringPayment.objects.filter(
        status=RecurringPayment.Status.ACTIVE,
        next_run_date__lte=as_of_date,
    ).order_by('next_run_date', 'created_at')
    if group is not None:
        due_qs = due_qs.filter(group=group)

    due_ids = list(due_qs.values_list('id', flat=True))
    results = {
        'processed': 0,
        'succeeded': 0,
        'failed': 0,
        'skipped': 0,
        'upcoming_notified': upcoming_summary['notified_schedules'],
    }
    for rp_id in due_ids:
        outcome = execute_recurring_payment(
            recurring_payment_id=rp_id,
            as_of_date=as_of_date,
        )
        results['processed'] += 1
        st = outcome['status']
        if st == 'success':
            results['succeeded'] += 1
        elif st == 'failed':
            results['failed'] += 1
        else:
            results['skipped'] += 1

    return results


@transaction.atomic
def create_group_announcement(*, group, actor, title, message):
    """Broadcast a Group Announcement notification to all active group members (OWNER/ADMIN only)."""
    _assert_active_contributor(
        group,
        actor,
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
    )
    title = (title or '').strip()
    message = (message or '').strip()
    if not title or not message:
        raise ValidationError('Announcement title and message are required.')

    recipient_ids = list(
        GroupMembership.objects.filter(
            group=group,
            status=GroupMembership.Status.ACTIVE,
        ).values_list('user_id', flat=True)
    )
    notifications = [
        Notification(
            recipient_id=uid,
            group=group,
            notification_type=Notification.NotificationType.ANNOUNCEMENT,
            title=f'[{group.name}] {title}'[:150],
            message=message,
            action_url=f'/notifications/?group={group.id}',
        )
        for uid in recipient_ids
    ]
    created = Notification.objects.bulk_create(notifications)
    AuditLog.objects.create(
        actor=actor,
        group=group,
        action='GROUP_ANNOUNCEMENT_POSTED',
        target_model='Group',
        target_id=str(group.id),
        after_state={'title': title, 'recipients': len(created)},
    )
    return created


@transaction.atomic
def post_group_message(*, group, sender, body):
    """Post a validated chat message from an active group contributor (excludes VIEWER)."""
    _assert_active_contributor(
        group,
        sender,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        },
    )
    cleaned = (body or '').strip()
    if not cleaned:
        raise ValidationError('Message cannot be empty.')
    if len(cleaned) > 1000:
        raise ValidationError('Message cannot exceed 1000 characters.')
    return GroupMessage.objects.create(group=group, sender=sender, body=cleaned)


def list_group_messages(*, group, viewer, limit=60):
    """List recent chat messages for an active group member (including VIEWER)."""
    _assert_active_contributor(
        group,
        viewer,
        {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
            GroupMembership.Role.VIEWER,
        },
    )
    recent = list(
        GroupMessage.objects.filter(group=group)
        .select_related('sender', 'sender__profile')
        .order_by('-created_at')[:limit]
    )
    recent.reverse()
    return recent


def mark_notifications_read_for_user(*, user, notification_ids=None):
    """Mark specific or all unread notifications as read for the given user."""
    qs = Notification.objects.filter(recipient=user, is_read=False)
    if notification_ids:
        qs = qs.filter(id__in=notification_ids)
    return qs.update(is_read=True, read_at=timezone.now())


def parse_report_month(month_str=None):
    """Parse a YYYY-MM report month string; default safely to the current local month."""
    if month_str:
        try:
            parts = str(month_str).strip().split('-')
            if len(parts) == 2:
                year, month = int(parts[0]), int(parts[1])
                return date(year, month, 1)
        except (ValueError, TypeError):
            pass
    today = timezone.localdate()
    return date(today.year, today.month, 1)


def get_group_analytics_report(*, group, user, report_month=None, require_admin=False):
    """
    Compute full group financial analytics strictly from backend PostgreSQL ledger data:
    total contributions, total expenses, remaining balance, member-wise contributions/expenses,
    monthly expense/contribution time-series, expense category breakdown, upcoming scheduled &
    pending payments, and selected-month report ledger rows.
    """
    allowed = (
        {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
        if require_admin
        else {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
            GroupMembership.Role.VIEWER,
        }
    )
    membership = _assert_active_contributor(group, user, allowed)

    wallet_summary = get_group_wallet_summary(group=group, user=user)
    month_start_date = parse_report_month(report_month)
    next_month_date = month_start_date + relativedelta(months=1)
    report_month_key = month_start_date.strftime('%Y-%m')

    expense_types = [
        Transaction.TransactionType.PAYOUT,
        Transaction.TransactionType.RECURRING_PAYOUT,
        Transaction.TransactionType.FEE,
    ]
    settled_qs = Transaction.objects.filter(
        group=group,
        status=Transaction.Status.SETTLED,
    )

    # Member-wise contributions and expenses across all active group members
    active_memberships = (
        GroupMembership.objects.filter(group=group, status=GroupMembership.Status.ACTIVE)
        .select_related('user', 'user__profile')
        .order_by('role', 'user__email')
    )
    contrib_by_user = {
        row['initiated_by']: row['total'] or Decimal('0.0000')
        for row in settled_qs.filter(transaction_type=Transaction.TransactionType.DEPOSIT)
        .values('initiated_by')
        .annotate(total=Sum('amount'))
    }
    expense_by_user = {
        row['initiated_by']: row['total'] or Decimal('0.0000')
        for row in settled_qs.filter(
            transaction_type__in=expense_types,
            direction=Transaction.Direction.DEBIT,
        )
        .values('initiated_by')
        .annotate(total=Sum('amount'))
    }
    month_contrib_by_user = {
        row['initiated_by']: row['total'] or Decimal('0.0000')
        for row in settled_qs.filter(
            transaction_type=Transaction.TransactionType.DEPOSIT,
            created_at__date__gte=month_start_date,
            created_at__date__lt=next_month_date,
        )
        .values('initiated_by')
        .annotate(total=Sum('amount'))
    }
    month_expense_by_user = {
        row['initiated_by']: row['total'] or Decimal('0.0000')
        for row in settled_qs.filter(
            transaction_type__in=expense_types,
            direction=Transaction.Direction.DEBIT,
            created_at__date__gte=month_start_date,
            created_at__date__lt=next_month_date,
        )
        .values('initiated_by')
        .annotate(total=Sum('amount'))
    }

    member_count = max(1, len(active_memberships))
    equal_expense_share = (
        wallet_summary['total_expenses'] / Decimal(member_count)
    ).quantize(Decimal('0.0001'))
    equal_contrib_share = (
        wallet_summary['total_contributions'] / Decimal(member_count)
    ).quantize(Decimal('0.0001'))

    member_breakdown = []
    for m in active_memberships:
        total_c = contrib_by_user.get(m.user_id, Decimal('0.0000'))
        total_e = expense_by_user.get(m.user_id, Decimal('0.0000'))
        month_c = month_contrib_by_user.get(m.user_id, Decimal('0.0000'))
        month_e = month_expense_by_user.get(m.user_id, Decimal('0.0000'))
        split_bal = (total_c - equal_expense_share).quantize(Decimal('0.0001'))
        if split_bal > Decimal('0.0000'):
            split_status = 'Ahead'
        elif split_bal < Decimal('0.0000'):
            split_status = 'Owes Pool'
        else:
            split_status = 'Even'
        display_name = m.user.profile.full_name if hasattr(m.user, 'profile') and m.user.profile.full_name else m.user.email
        member_breakdown.append(
            {
                'user_id': str(m.user_id),
                'email': m.user.email,
                'name': display_name,
                'role': m.get_role_display(),
                'contributions': total_c,
                'expenses': total_e,
                'month_contributions': month_c,
                'month_expenses': month_e,
                'net': total_c - total_e,
                'fair_share': equal_expense_share,
                'split_balance': split_bal,
                'split_status': split_status,
            }
        )

    # Greedy minimal-transfer settle-up plan to equalize active member contributions
    debtors = []
    creditors = []
    for row in member_breakdown:
        diff = (row['contributions'] - equal_contrib_share).quantize(Decimal('0.01'))
        if diff <= Decimal('-0.01'):
            debtors.append({'row': row, 'rem': -diff})
        elif diff >= Decimal('0.01'):
            creditors.append({'row': row, 'rem': diff})
    debtors.sort(key=lambda x: x['rem'], reverse=True)
    creditors.sort(key=lambda x: x['rem'], reverse=True)

    settlement_plan = []
    d_idx, c_idx = 0, 0
    while d_idx < len(debtors) and c_idx < len(creditors):
        d = debtors[d_idx]
        c = creditors[c_idx]
        amt = min(d['rem'], c['rem']).quantize(Decimal('0.01'))
        if amt >= Decimal('0.01'):
            settlement_plan.append(
                {
                    'from_name': d['row']['name'],
                    'from_email': d['row']['email'],
                    'to_name': c['row']['name'],
                    'to_email': c['row']['email'],
                    'amount': amt,
                    'currency': wallet_summary['currency'],
                }
            )
        d['rem'] -= amt
        c['rem'] -= amt
        if d['rem'] < Decimal('0.01'):
            d_idx += 1
        if c['rem'] < Decimal('0.01'):
            c_idx += 1

    # Monthly series (6-month rolling window ending at report_month)
    window_start = month_start_date - relativedelta(months=5)
    monthly_contrib_map = {}
    for row in (
        settled_qs.filter(
            transaction_type=Transaction.TransactionType.DEPOSIT,
            created_at__date__gte=window_start,
            created_at__date__lt=next_month_date,
        )
        .annotate(month=TruncMonth('created_at'))
        .values('month')
        .annotate(total=Sum('amount'))
    ):
        if row['month']:
            monthly_contrib_map[row['month'].strftime('%Y-%m')] = row['total'] or Decimal('0.0000')

    monthly_expense_map = {}
    for row in (
        settled_qs.filter(
            transaction_type__in=expense_types,
            direction=Transaction.Direction.DEBIT,
            created_at__date__gte=window_start,
            created_at__date__lt=next_month_date,
        )
        .annotate(month=TruncMonth('created_at'))
        .values('month')
        .annotate(total=Sum('amount'))
    ):
        if row['month']:
            monthly_expense_map[row['month'].strftime('%Y-%m')] = row['total'] or Decimal('0.0000')

    monthly_series = []
    for offset in range(5, -1, -1):
        m_dt = month_start_date - relativedelta(months=offset)
        key = m_dt.strftime('%Y-%m')
        monthly_series.append(
            {
                'month_key': key,
                'label': m_dt.strftime('%b %Y'),
                'contributions': monthly_contrib_map.get(key, Decimal('0.0000')),
                'expenses': monthly_expense_map.get(key, Decimal('0.0000')),
            }
        )

    # Expense categories breakdown
    raw_categories = (
        settled_qs.filter(
            transaction_type__in=expense_types,
            direction=Transaction.Direction.DEBIT,
        )
        .values('reason_label')
        .annotate(total=Sum('amount'), tx_count=Count('id'))
        .order_by('-total')
    )
    total_exp = wallet_summary['total_expenses']
    expense_categories = []
    for row in raw_categories:
        cat_name = (row['reason_label'] or '').strip() or 'Other expenses'
        cat_total = row['total'] or Decimal('0.0000')
        pct = float((cat_total / total_exp) * 100) if total_exp > Decimal('0.0000') else 0.0
        expense_categories.append(
            {
                'category': cat_name,
                'total': cat_total,
                'count': row['tx_count'],
                'percentage': round(pct, 1),
            }
        )

    # Upcoming payments (active recurring schedules + pending payment requests)
    avail_bal = wallet_summary['available_balance']
    upcoming_schedules = []
    for rp in (
        RecurringPayment.objects.filter(group=group, status=RecurringPayment.Status.ACTIVE)
        .select_related('created_by')
        .order_by('next_run_date', 'created_at')
    ):
        upcoming_schedules.append(
            {
                'id': str(rp.id),
                'title': rp.title,
                'recipient': rp.recipient_or_rail,
                'amount': rp.amount,
                'currency': rp.currency,
                'frequency': rp.get_frequency_display(),
                'due_date': rp.next_run_date,
                'sufficient_funds': avail_bal >= rp.amount,
                'kind': 'Recurring',
            }
        )

    pending_requests = []
    for pr in (
        PaymentRequest.objects.filter(
            group=group,
            status__in=[
                PaymentRequest.Status.PENDING_GROUP_APPROVAL,
                PaymentRequest.Status.PENDING_PLATFORM_REVIEW,
            ],
        )
        .select_related('requested_by')
        .order_by('payment_date', '-created_at')
    ):
        pending_requests.append(
            {
                'id': str(pr.id),
                'title': f'{pr.get_payment_reason_display()}: {pr.reason}'[:80],
                'recipient': pr.recipient_name,
                'amount': pr.amount,
                'currency': pr.currency,
                'frequency': pr.get_status_display(),
                'due_date': pr.payment_date,
                'sufficient_funds': True,  # Already reserved from available balance
                'kind': 'Pending Approval',
            }
        )

    upcoming_payments = upcoming_schedules + pending_requests
    upcoming_total = sum((item['amount'] for item in upcoming_payments), Decimal('0.0000'))

    # Selected month detail summary + ledger rows for monthly report exports
    selected_month_transactions = list(
        settled_qs.filter(
            created_at__date__gte=month_start_date,
            created_at__date__lt=next_month_date,
        )
        .select_related('initiated_by', 'approved_by')
        .order_by('created_at')
    )
    selected_month_contributions = monthly_contrib_map.get(report_month_key, Decimal('0.0000'))
    selected_month_expenses = monthly_expense_map.get(report_month_key, Decimal('0.0000'))

    return {
        'group': group,
        'membership': membership,
        'is_group_admin': membership.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN},
        'currency': wallet_summary['currency'],
        'report_month': report_month_key,
        'report_month_label': month_start_date.strftime('%B %Y'),
        'total_contributions': wallet_summary['total_contributions'],
        'total_expenses': wallet_summary['total_expenses'],
        'remaining_balance': wallet_summary['available_balance'],
        'reserved_balance': wallet_summary['reserved_balance'],
        'pending_balance': wallet_summary['pending_balance'],
        'wallet_balance': wallet_summary['wallet_balance'],
        'fair_share_per_member': equal_expense_share,
        'settlement_plan': settlement_plan,
        'member_breakdown': member_breakdown,
        'monthly_series': monthly_series,
        'expense_categories': expense_categories,
        'upcoming_payments': upcoming_payments,
        'upcoming_total': upcoming_total,
        'selected_month_contributions': selected_month_contributions,
        'selected_month_expenses': selected_month_expenses,
        'selected_month_transactions': selected_month_transactions,
    }
