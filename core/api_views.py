from datetime import date
from decimal import InvalidOperation
import hmac
import uuid

from django.conf import settings

from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response

from .models import (
    AuditLog,
    ContributionRequest,
    Group,
    GroupInvitation,
    GroupMembership,
    Notification,
    PaymentRequest,
    RecurringPayment,
    Transaction,
)
from .permissions import FinancialRateThrottle, IsVerifiedAuthenticated
from .security import get_client_ip
from .serializers import (
    ContributionRequestSerializer,
    GroupMessageSerializer,
    GroupSerializer,
    NotificationSerializer,
    PaymentRequestSerializer,
    RecurringPaymentSerializer,
    SpendingLimitSerializer,
    TransactionSerializer,
)
from .services import (
    DuplicateTransactionError,
    InsufficientFundsError,
    approve_contribution_request,
    approve_payment_request,
    clear_pending_contribution,
    create_group_announcement,
    create_group_with_wallet,
    create_recurring_payment,
    deposit_to_group_wallet,
    execute_internal_transfer,
    get_group_analytics_report,
    get_group_member_spending,
    get_group_wallet_summary,
    join_group_by_code,
    list_group_messages,
    mark_notifications_read_for_user,
    post_group_message,
    process_due_recurring_payments,
    regenerate_invitation_code,
    reject_contribution_request,
    reject_payment_request,
    remove_group_member,
    reverse_settled_transaction,
    revoke_group_invitation,
    set_contribution_approval_required,
    set_member_payment_controls,
    submit_payment_request,
    toggle_group_wallet_freeze,
    update_group_spending_limit,
    update_member_role,
    update_recurring_payment_status,
)


def _parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ('true', '1', 'yes', 'on'):
        return True
    if text in ('false', '0', 'no', 'off', ''):
        return False
    raise ValidationError(f'Invalid boolean value: {value}')


def _require_group_membership(group, user, request=None):
    membership = GroupMembership.objects.filter(
        group=group,
        user=user,
        status=GroupMembership.Status.ACTIVE,
    ).first()
    if not membership:
        if user and user.is_authenticated:
            AuditLog.objects.create(
                actor=user,
                group=group,
                action='UNAUTHORIZED_WALLET_ACCESS_ATTEMPT',
                target_model='Group',
                target_id=str(group.id),
                ip_address=get_client_ip(request) if request else None,
            )
        raise PermissionDenied('You do not belong to this group.')
    return membership


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_groups(request):
    """List groups the authenticated user belongs to, or create a new group + wallet."""
    if request.method == 'GET':
        groups = (
            Group.objects.filter(
                memberships__user=request.user,
                memberships__status=GroupMembership.Status.ACTIVE,
            )
            .select_related('wallet', 'spending_limit', 'owner')
            .prefetch_related('memberships')
            .distinct()
            .order_by('-created_at')
        )
        serializer = GroupSerializer(groups, many=True, context={'request': request})
        return Response(serializer.data)

    name = (request.data.get('name') or '').strip()
    if not name:
        return Response({'detail': 'Group name is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        group = create_group_with_wallet(
            owner=request.user,
            name=name,
            currency=request.data.get('currency', 'USD'),
            description=request.data.get('description', ''),
            target_amount=request.data.get('target_amount', '0'),
            max_members=request.data.get('max_members', 10),
            auto_approve_limit=request.data.get('auto_approve_limit', '50'),
        )
    except (ValidationError, ValueError, TypeError, InvalidOperation) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    serializer = GroupSerializer(group, context={'request': request})
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_join_group(request):
    """Join a Group using its unique invitation code."""
    code = request.data.get('invitation_code', '')
    try:
        membership = join_group_by_code(invitation_code=code, user=request.user)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        GroupSerializer(membership.group, context={'request': request}).data,
        status=status.HTTP_200_OK,
    )


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_regenerate_invite_code(request, group_id):
    """Regenerate a Group's unique invitation code (Owner/Admin only)."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        new_code = regenerate_invitation_code(group=group, actor=request.user)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    return Response({'invitation_code': new_code})


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_revoke_invitation(request, group_id, invitation_id):
    """Revoke a pending GroupInvitation link (Owner/Admin only)."""
    group = get_object_or_404(Group, pk=group_id)
    invitation = get_object_or_404(GroupInvitation, pk=invitation_id, group=group)
    try:
        revoked = revoke_group_invitation(group=group, actor=request.user, invitation=invitation)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'id': str(revoked.id), 'status': revoked.status})


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_update_member_role(request, group_id, membership_id):
    """Assign or update a member's role (enforcing single active ADMIN)."""
    group = get_object_or_404(Group, pk=group_id)
    membership = get_object_or_404(GroupMembership, pk=membership_id, group=group)
    new_role = (request.data.get('role') or '').upper()
    try:
        updated = update_member_role(
            group=group,
            actor=request.user,
            target_membership=membership,
            new_role=new_role,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'id': str(updated.id), 'role': updated.role, 'status': updated.status})


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_remove_member(request, group_id, membership_id):
    """Remove/suspend a group member (RBAC checked)."""
    group = get_object_or_404(Group, pk=group_id)
    membership = get_object_or_404(GroupMembership, pk=membership_id, group=group)
    try:
        removed = remove_group_member(
            group=group,
            actor=request.user,
            target_membership=membership,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'id': str(removed.id), 'status': removed.status})


@api_view(['GET'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_wallet_summary(request, group_id):
    """Return backend-computed Shared Wallet balance, contributions, expenses, and summary."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        _require_group_membership(group, request.user, request=request)
        summary = get_group_wallet_summary(group=group, user=request.user)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    tx_sum = summary['transaction_summary']
    return Response(
        {
            'group_id': str(group.id),
            'group_name': group.name,
            'currency': summary['currency'],
            'demo_money_only': summary['demo_money_only'],
            'wallet_status': summary['wallet'].status,
            'your_role': summary['membership'].role,
            'can_initiate_transactions': summary['can_initiate_transactions'],
            'wallet_balance': f"{summary['wallet_balance']:.4f}",
            'available_balance': f"{summary['available_balance']:.4f}",
            'reserved_balance': f"{summary['reserved_balance']:.4f}",
            'pending_balance': f"{summary['pending_balance']:.4f}",
            'total_contributions': f"{summary['total_contributions']:.4f}",
            'total_expenses': f"{summary['total_expenses']:.4f}",
            'transaction_summary': {
                'settled_deposits_count': tx_sum['settled_deposits_count'],
                'settled_deposits_total': f"{tx_sum['settled_deposits_total']:.4f}",
                'settled_expenses_count': tx_sum['settled_expenses_count'],
                'settled_expenses_total': f"{tx_sum['settled_expenses_total']:.4f}",
                'pending_deposits_count': tx_sum['pending_deposits_count'],
                'pending_deposits_total': f"{tx_sum['pending_deposits_total']:.4f}",
                'active_reserved_count': tx_sum['active_reserved_count'],
                'active_reserved_total': f"{tx_sum['active_reserved_total']:.4f}",
                'total_transactions_count': tx_sum['total_transactions_count'],
            },
        }
    )


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_deposit(request, group_id):
    """Idempotently deposit funds into a GroupWallet."""
    group = get_object_or_404(Group, pk=group_id)
    amount = request.data.get('amount')
    if not amount:
        return Response({'detail': 'Amount is required.'}, status=status.HTTP_400_BAD_REQUEST)

    idempotency_key = request.data.get('idempotency_key') or str(uuid.uuid4())
    payment_method = request.data.get('payment_method', 'CARD')
    note = request.data.get('note', '')

    try:
        contrib = deposit_to_group_wallet(
            group=group,
            user=request.user,
            amount=amount,
            idempotency_key=idempotency_key,
            payment_method=payment_method,
            note=note,
            settle_immediately=(payment_method != 'ACH'),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except DuplicateTransactionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
    except (ValidationError, ValueError, TypeError, InvalidOperation) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(ContributionRequestSerializer(contrib).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_payments(request, group_id):
    """List group payment requests or submit a new payment request."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        _require_group_membership(group, request.user, request=request)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        reqs = PaymentRequest.objects.filter(group=group).select_related(
            'requested_by', 'reviewed_by'
        ).order_by('-created_at')
        return Response(PaymentRequestSerializer(reqs, many=True).data)

    amount = request.data.get('amount')
    recipient_name = (request.data.get('recipient_name') or '').strip()
    payment_reason = (request.data.get('payment_reason') or '').strip()
    description = (request.data.get('description') or request.data.get('reason') or '').strip()
    raw_payment_date = request.data.get('payment_date')
    if raw_payment_date:
        try:
            payment_date = date.fromisoformat(str(raw_payment_date))
        except ValueError:
            return Response(
                {'detail': 'payment_date must be a valid YYYY-MM-DD date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    else:
        payment_date = timezone.localdate()
    if not amount or not recipient_name or not payment_reason or not description:
        return Response(
            {'detail': 'amount, recipient_name, payment_reason, and description are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    idempotency_key = request.data.get('idempotency_key') or str(uuid.uuid4())
    try:
        pay_req = submit_payment_request(
            group=group,
            user=request.user,
            amount=amount,
            recipient_name=recipient_name,
            payment_reason=payment_reason,
            reason=description,
            payment_date=payment_date,
            idempotency_key=idempotency_key,
            request_type=request.data.get('request_type', PaymentRequest.RequestType.BANK_PAYOUT),
            receipt_reference=request.data.get('receipt_reference', ''),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except DuplicateTransactionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
    except (InsufficientFundsError, ValidationError, ValueError, TypeError, InvalidOperation) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(PaymentRequestSerializer(pay_req).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_payment_decision(request, payment_id):
    """Approve or reject a pending PaymentRequest as an authorized Group Owner/Admin."""
    pay_req = get_object_or_404(PaymentRequest, pk=payment_id)
    decision = (request.data.get('decision') or '').upper()
    note = request.data.get('decision_note', '')

    try:
        if decision == 'APPROVE':
            updated = approve_payment_request(
                payment_request=pay_req,
                reviewer=request.user,
                decision_note=note,
            )
        elif decision == 'REJECT':
            updated = reject_payment_request(
                payment_request=pay_req,
                reviewer=request.user,
                decision_note=note,
            )
        else:
            return Response(
                {'detail': 'decision must be APPROVE or REJECT.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except (InsufficientFundsError, ValidationError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(PaymentRequestSerializer(updated).data)


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_contributions(request, group_id):
    """List contribution requests (with optional status filter) or submit a new contribution request."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        _require_group_membership(group, request.user, request=request)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        qs = ContributionRequest.objects.filter(group=group).select_related(
            'contributor', 'reviewed_by'
        ).order_by('-created_at')
        st = (request.GET.get('status') or '').strip()
        if st and st != 'all':
            qs = qs.filter(status=st)
        return Response(ContributionRequestSerializer(qs, many=True).data)

    amount = request.data.get('amount')
    if not amount:
        return Response({'detail': 'amount is required.'}, status=status.HTTP_400_BAD_REQUEST)
    idempotency_key = request.data.get('idempotency_key') or str(uuid.uuid4())
    payment_method = request.data.get('payment_method', ContributionRequest.PaymentMethod.CARD)
    note = request.data.get('note', '')

    try:
        contrib = deposit_to_group_wallet(
            group=group,
            user=request.user,
            amount=amount,
            idempotency_key=idempotency_key,
            payment_method=payment_method,
            note=note,
            settle_immediately=(payment_method != 'ACH'),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except DuplicateTransactionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
    except (ValidationError, ValueError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(ContributionRequestSerializer(contrib).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_contribution_decision(request, contribution_id):
    """Approve or reject a pending ContributionRequest as Group Owner/Admin."""
    contrib = get_object_or_404(ContributionRequest, pk=contribution_id)
    decision = (request.data.get('decision') or '').upper()
    note = request.data.get('decision_note', '')

    try:
        if decision == 'APPROVE':
            updated = approve_contribution_request(
                contribution_request=contrib,
                reviewer=request.user,
                decision_note=note,
            )
        elif decision == 'REJECT':
            updated = reject_contribution_request(
                contribution_request=contrib,
                reviewer=request.user,
                decision_note=note,
            )
        elif decision == 'CLEAR_ACH':
            updated = clear_pending_contribution(
                contribution_request=contrib,
                actor=request.user,
                decision_note=note,
            )
        else:
            return Response(
                {'detail': 'decision must be APPROVE, REJECT, or CLEAR_ACH.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(ContributionRequestSerializer(updated).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_toggle_contribution_approval(request, group_id):
    """Enable or disable contribution approval for a group (Owner/Admin only)."""
    group = get_object_or_404(Group, pk=group_id)
    required = request.data.get('require_contribution_approval')
    if required is None:
        return Response(
            {'detail': 'require_contribution_approval boolean is required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        parsed_required = _parse_bool(required)
        limit = set_contribution_approval_required(
            group=group,
            actor=request.user,
            required=parsed_required,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {
            'group_id': str(group.id),
            'require_contribution_approval': limit.require_contribution_approval,
        }
    )


@api_view(['GET'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_transactions(request, group_id):
    """Return ledger transactions strictly scoped to the verified group member."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        _require_group_membership(group, request.user, request=request)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    txs = Transaction.objects.filter(group=group).select_related(
        'group', 'initiated_by', 'approved_by', 'reversed_transaction'
    ).order_by('-created_at')
    return Response(TransactionSerializer(txs, many=True).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_reverse_transaction(request, tx_id):
    """Create a reversal entry for an immutable completed (SETTLED) transaction."""
    tx = get_object_or_404(Transaction, pk=tx_id)
    reason = (request.data.get('reason') or '').strip()
    idempotency_key = request.data.get('idempotency_key') or str(uuid.uuid4())
    try:
        reversal = reverse_settled_transaction(
            original_tx=tx,
            actor=request.user,
            reversal_reason=reason,
            idempotency_key=idempotency_key,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except DuplicateTransactionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
    except (InsufficientFundsError, ValidationError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(TransactionSerializer(reversal).data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsVerifiedAuthenticated])
def api_notifications(request):
    """List authenticated user's notifications with optional type and unread filters."""
    qs = Notification.objects.filter(recipient=request.user).select_related('group')
    notif_type = (request.GET.get('type') or '').strip()
    if notif_type and notif_type != 'all':
        qs = qs.filter(notification_type=notif_type)
    if request.GET.get('unread') in ('1', 'true', 'yes'):
        qs = qs.filter(is_read=False)
    notifs = qs.order_by('-created_at')[:50]
    return Response(NotificationSerializer(notifs, many=True).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_notification_read(request, notif_id):
    """Mark one notification as read for its owner."""
    notif = get_object_or_404(Notification, pk=notif_id, recipient=request.user)
    if not notif.is_read:
        notif.is_read = True
        notif.read_at = timezone.now()
        notif.save(update_fields=['is_read', 'read_at'])
    return Response(NotificationSerializer(notif).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_notifications_mark_all_read(request):
    """Mark all unread notifications as read for the authenticated user."""
    updated_count = mark_notifications_read_for_user(user=request.user)
    return Response({'marked_read': updated_count})


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_announcement(request, group_id):
    """Broadcast a group announcement notification to all active members (OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        created = create_group_announcement(
            group=group,
            actor=request.user,
            title=request.data.get('title', ''),
            message=request.data.get('message', ''),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {'group_id': str(group.id), 'notified_members': len(created)},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_admin_controls(request, group_id):
    """Return group spending limits, freeze status, and per-member spending (OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        spending_rows = get_group_member_spending(group=group, actor=request.user)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    limit = group.spending_limit
    return Response(
        {
            'group_id': str(group.id),
            'group_name': group.name,
            'wallet_status': group.wallet.status,
            'frozen_by_platform': group.wallet.frozen_by_platform,
            'limits': SpendingLimitSerializer(limit).data,
            'member_spending': [
                {
                    'membership_id': str(r['membership'].id),
                    'email': r['membership'].user.email,
                    'role': r['membership'].role,
                    'can_make_payments': r['membership'].can_make_payments,
                    'individual_spending_limit': (
                        f"{r['membership'].individual_spending_limit:.4f}"
                        if r['membership'].individual_spending_limit is not None
                        else None
                    ),
                    'daily_spent': f"{r['daily_spent']:.4f}",
                    'weekly_spent': f"{r['weekly_spent']:.4f}",
                    'monthly_spent': f"{r['monthly_spent']:.4f}",
                    'total_spent': f"{r['total_spent']:.4f}",
                    'request_count': r['request_count'],
                }
                for r in spending_rows
            ],
        }
    )


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_admin_limits(request, group_id):
    """Update daily/weekly/monthly limits and toggles (OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    limit = group.spending_limit
    try:
        updated = update_group_spending_limit(
            group=group,
            actor=request.user,
            auto_approve_limit=request.data.get('auto_approve_limit', limit.auto_approve_limit),
            single_transaction_max=request.data.get('single_transaction_max', limit.single_transaction_max),
            daily_payout_cap=request.data.get('daily_payout_cap', limit.daily_payout_cap),
            weekly_payout_cap=request.data.get('weekly_payout_cap', limit.weekly_payout_cap),
            monthly_payout_cap=request.data.get('monthly_payout_cap', limit.monthly_payout_cap),
            required_admin_approvals=request.data.get('required_admin_approvals', limit.required_admin_approvals),
            allow_self_approval=_parse_bool(
                request.data.get('allow_self_approval'), default=limit.allow_self_approval
            ),
            member_payments_enabled=_parse_bool(
                request.data.get('member_payments_enabled'), default=limit.member_payments_enabled
            ),
            require_contribution_approval=_parse_bool(
                request.data.get('require_contribution_approval'),
                default=limit.require_contribution_approval,
            ),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except (ValidationError, ValueError, TypeError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(SpendingLimitSerializer(updated).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_admin_member_controls(request, group_id, membership_id):
    """Set individual member spending limit and payment toggle (OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    membership = get_object_or_404(GroupMembership, pk=membership_id, group=group)
    try:
        updated = set_member_payment_controls(
            group=group,
            actor=request.user,
            target_membership=membership,
            individual_spending_limit=request.data.get('individual_spending_limit'),
            can_make_payments=_parse_bool(request.data.get('can_make_payments'), default=True),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except (ValidationError, ValueError, TypeError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {
            'membership_id': str(updated.id),
            'individual_spending_limit': (
                f'{updated.individual_spending_limit:.4f}'
                if updated.individual_spending_limit is not None
                else None
            ),
            'can_make_payments': updated.can_make_payments,
        }
    )


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_group_admin_freeze(request, group_id):
    """Freeze or unfreeze group transactions (OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        wallet = toggle_group_wallet_freeze(
            group=group,
            actor=request.user,
            reason=request.data.get('reason', ''),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({'group_id': str(group.id), 'wallet_status': wallet.status})


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_recurring_payments(request, group_id):
    """List or create recurring demo payment schedules for a group."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        _require_group_membership(group, request.user, request=request)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        qs = (
            RecurringPayment.objects.filter(group=group)
            .select_related('created_by')
            .prefetch_related('executions__transaction')
            .order_by('next_run_date', '-created_at')
        )
        return Response(RecurringPaymentSerializer(qs, many=True).data)

    try:
        start_raw = request.data.get('start_date')
        end_raw = request.data.get('end_date')
        next_raw = request.data.get('next_run_date')
        start_d = date.fromisoformat(start_raw) if start_raw else timezone.localdate()
        end_d = date.fromisoformat(end_raw) if end_raw else None
        next_d = date.fromisoformat(next_raw) if next_raw else start_d

        rp = create_recurring_payment(
            group=group,
            user=request.user,
            title=request.data.get('title', ''),
            recipient_or_rail=request.data.get('recipient_or_rail', ''),
            amount=request.data.get('amount'),
            frequency=request.data.get('frequency', RecurringPayment.Frequency.MONTHLY),
            custom_interval_days=request.data.get('custom_interval_days'),
            start_date=start_d,
            end_date=end_d,
            next_run_date=next_d,
            payment_reason=request.data.get(
                'payment_reason', PaymentRequest.PaymentReason.OTHER_EXPENSES
            ),
            description=request.data.get('description', ''),
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except (ValidationError, ValueError, TypeError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(RecurringPaymentSerializer(rp).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_recurring_payment_status(request, recurring_id):
    """Pause, resume, or cancel a recurring payment schedule."""
    rp = get_object_or_404(RecurringPayment, pk=recurring_id)
    action = request.data.get('action', '')
    next_raw = request.data.get('next_run_date')
    try:
        next_d = date.fromisoformat(next_raw) if next_raw else None
        updated = update_recurring_payment_status(
            recurring_payment=rp,
            actor=request.user,
            action=action,
            next_run_date=next_d,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except (ValidationError, ValueError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(RecurringPaymentSerializer(updated).data)


@api_view(['POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_run_group_recurring_payments(request, group_id):
    """Run due recurring demo payments for a group (Group OWNER/ADMIN only)."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        membership = _require_group_membership(group, request.user, request=request)
        if membership.role not in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}:
            raise PermissionDenied('Only Group Owners or Admins can trigger scheduled execution.')
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    as_of_raw = request.data.get('as_of_date')
    try:
        as_of_d = date.fromisoformat(as_of_raw) if as_of_raw else None
    except (ValueError, TypeError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    summary = process_due_recurring_payments(as_of_date=as_of_d, group=group)
    return Response(summary)


@api_view(['GET'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_analytics(request, group_id):
    """Return group financial analytics metrics, member breakdowns, categories, and upcoming payments."""
    group = get_object_or_404(Group, pk=group_id)
    month = (request.GET.get('month') or '').strip() or None
    try:
        report = get_group_analytics_report(
            group=group,
            user=request.user,
            report_month=month,
            require_admin=False,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

    return Response(
        {
            'group_id': str(group.id),
            'group_name': group.name,
            'currency': report['currency'],
            'report_month': report['report_month'],
            'report_month_label': report['report_month_label'],
            'total_contributions': f"{report['total_contributions']:.4f}",
            'total_expenses': f"{report['total_expenses']:.4f}",
            'remaining_balance': f"{report['remaining_balance']:.4f}",
            'reserved_balance': f"{report['reserved_balance']:.4f}",
            'pending_balance': f"{report['pending_balance']:.4f}",
            'fair_share_per_member': f"{report['fair_share_per_member']:.4f}",
            'settlement_plan': [
                {
                    **step,
                    'amount': f"{step['amount']:.2f}",
                }
                for step in report['settlement_plan']
            ],
            'selected_month_contributions': f"{report['selected_month_contributions']:.4f}",
            'selected_month_expenses': f"{report['selected_month_expenses']:.4f}",
            'member_breakdown': [
                {
                    **row,
                    'contributions': f"{row['contributions']:.4f}",
                    'expenses': f"{row['expenses']:.4f}",
                    'month_contributions': f"{row['month_contributions']:.4f}",
                    'month_expenses': f"{row['month_expenses']:.4f}",
                    'net': f"{row['net']:.4f}",
                    'fair_share': f"{row['fair_share']:.4f}",
                    'split_balance': f"{row['split_balance']:.4f}",
                }
                for row in report['member_breakdown']
            ],
            'monthly_series': [
                {
                    'month_key': m['month_key'],
                    'label': m['label'],
                    'contributions': f"{m['contributions']:.4f}",
                    'expenses': f"{m['expenses']:.4f}",
                }
                for m in report['monthly_series']
            ],
            'expense_categories': [
                {
                    **cat,
                    'total': f"{cat['total']:.4f}",
                }
                for cat in report['expense_categories']
            ],
            'upcoming_payments': [
                {
                    **up,
                    'amount': f"{up['amount']:.4f}",
                    'due_date': up['due_date'].isoformat(),
                }
                for up in report['upcoming_payments']
            ],
            'upcoming_total': f"{report['upcoming_total']:.4f}",
        }
    )


@api_view(['GET', 'POST'])
@permission_classes([permissions.AllowAny])
def api_vercel_cron_process_recurring(request):
    """
    Secret-protected endpoint for Vercel Cron Jobs to process due recurring demo
    payments and send upcoming reminders in serverless deployments.
    """
    expected_secret = (getattr(settings, 'CRON_SECRET', '') or '').strip()
    auth_header = (request.META.get('HTTP_AUTHORIZATION') or '').strip()
    if not expected_secret or not hmac.compare_digest(auth_header, f'Bearer {expected_secret}'):
        return Response(
            {'detail': 'Invalid or missing CRON_SECRET authorization.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    summary = process_due_recurring_payments()
    return Response(summary)


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
def api_group_chat(request, group_id):
    """List recent group chat messages or post a new message for active group members."""
    group = get_object_or_404(Group, pk=group_id)
    try:
        if request.method == 'GET':
            msgs = list_group_messages(group=group, viewer=request.user, limit=60)
            return Response(GroupMessageSerializer(msgs, many=True).data)
        msg = post_group_message(
            group=group,
            sender=request.user,
            body=request.data.get('body', ''),
        )
        return Response(GroupMessageSerializer(msg).data, status=status.HTTP_201_CREATED)
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValidationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'POST'])
@permission_classes([IsVerifiedAuthenticated])
@throttle_classes([FinancialRateThrottle])
def api_transfers(request):
    """List internal wallet transfers for user's groups or execute a simulated transfer."""
    group_ids = list(
        GroupMembership.objects.filter(
            user=request.user,
            status=GroupMembership.Status.ACTIVE,
        ).values_list('group_id', flat=True)
    )
    if request.method == 'GET':
        qs = (
            Transaction.objects.filter(
                group_id__in=group_ids,
                transaction_type__in=[
                    Transaction.TransactionType.TRANSFER_OUT,
                    Transaction.TransactionType.TRANSFER_IN,
                ],
            )
            .select_related('group', 'initiated_by', 'approved_by')
            .order_by('-created_at')[:50]
        )
        return Response(TransactionSerializer(qs, many=True).data)

    source_group_id = request.data.get('source_group_id')
    dest_group_id = request.data.get('destination_group_id')
    dest_invite_code = (request.data.get('destination_invitation_code') or '').strip()
    recipient_email = (request.data.get('recipient_email') or '').strip().lower()
    amount = request.data.get('amount')
    payment_reason = (request.data.get('payment_reason') or '').strip()
    description = (request.data.get('description') or '').strip()
    idempotency_key = request.data.get('idempotency_key') or str(uuid.uuid4())

    if not source_group_id or not amount or not payment_reason or not description:
        return Response(
            {'detail': 'source_group_id, amount, payment_reason, and description are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    source_group = get_object_or_404(Group, pk=source_group_id)
    dest_group = None
    if dest_invite_code:
        dest_group = get_object_or_404(Group, invitation_code__iexact=dest_invite_code)
    elif dest_group_id:
        dest_group = get_object_or_404(Group, pk=dest_group_id)
        if not GroupMembership.objects.filter(
            group=dest_group, user=request.user, status=GroupMembership.Status.ACTIVE
        ).exists():
            return Response(
                {'detail': 'Destination group requires membership or an invitation code.'},
                status=status.HTTP_403_FORBIDDEN,
            )
    else:
        return Response(
            {'detail': 'destination_group_id or destination_invitation_code is required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    recipient_user = None
    if recipient_email:
        from django.contrib.auth import get_user_model

        UserModel = get_user_model()
        recipient_user = UserModel.objects.filter(email__iexact=recipient_email, is_active=True).first()
        if not recipient_user:
            return Response({'detail': 'Recipient user not found.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        out_tx, in_tx = execute_internal_transfer(
            source_group=source_group,
            destination_group=dest_group,
            actor=request.user,
            amount=amount,
            payment_reason=payment_reason,
            description=description,
            idempotency_key=idempotency_key,
            recipient_user=recipient_user,
        )
    except PermissionDenied as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except DuplicateTransactionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
    except (InsufficientFundsError, ValidationError, ValueError, TypeError, InvalidOperation) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {
            'outgoing': TransactionSerializer(out_tx).data,
            'incoming': TransactionSerializer(in_tx).data,
        },
        status=status.HTTP_201_CREATED,
    )
