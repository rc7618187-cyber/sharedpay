from rest_framework import serializers

from .models import (
    ContributionRequest,
    Group,
    GroupMembership,
    GroupMessage,
    GroupWallet,
    Notification,
    PaymentRequest,
    RecurringPayment,
    RecurringPaymentExecution,
    SpendingLimit,
    Transaction,
)


class GroupWalletSerializer(serializers.ModelSerializer):
    class Meta:
        model = GroupWallet
        fields = (
            'id',
            'currency',
            'available_balance',
            'pending_balance',
            'reserved_balance',
            'status',
            'version',
            'updated_at',
        )


class SpendingLimitSerializer(serializers.ModelSerializer):
    class Meta:
        model = SpendingLimit
        fields = (
            'auto_approve_limit',
            'single_transaction_max',
            'daily_payout_cap',
            'weekly_payout_cap',
            'monthly_payout_cap',
            'required_admin_approvals',
            'allow_self_approval',
            'member_payments_enabled',
            'require_contribution_approval',
        )


class GroupSerializer(serializers.ModelSerializer):
    wallet = GroupWalletSerializer(read_only=True)
    spending_limit = SpendingLimitSerializer(read_only=True)
    owner_email = serializers.EmailField(source='owner.email', read_only=True)
    my_role = serializers.SerializerMethodField()

    class Meta:
        model = Group
        fields = (
            'id',
            'name',
            'slug',
            'description',
            'currency',
            'target_amount',
            'max_members',
            'invitation_code',
            'status',
            'owner_email',
            'my_role',
            'wallet',
            'spending_limit',
            'created_at',
        )

    def get_my_role(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return None
        # Use prefetched memberships when available to avoid N+1 queries on lists.
        cache_dict = getattr(obj, '_prefetched_objects_cache', {})
        if 'memberships' in cache_dict:
            for m in cache_dict['memberships']:
                if m.user_id == request.user.id and m.status == GroupMembership.Status.ACTIVE:
                    return m.role
            return None
        membership = obj.memberships.filter(
            user=request.user,
            status=GroupMembership.Status.ACTIVE,
        ).first()
        return membership.role if membership else None


class TransactionSerializer(serializers.ModelSerializer):
    group_name = serializers.CharField(source='group.name', read_only=True)
    initiated_by_email = serializers.EmailField(source='initiated_by.email', read_only=True)
    approved_by_email = serializers.EmailField(source='approved_by.email', read_only=True, default=None)

    class Meta:
        model = Transaction
        fields = (
            'id',
            'reference_code',
            'group',
            'group_name',
            'initiated_by_email',
            'approved_by_email',
            'counterparty_name',
            'reason_label',
            'reversed_transaction',
            'transaction_type',
            'direction',
            'status',
            'amount',
            'currency',
            'balance_before',
            'balance_after',
            'idempotency_key',
            'description',
            'created_at',
            'settled_at',
        )


class ContributionRequestSerializer(serializers.ModelSerializer):
    contributor_email = serializers.EmailField(source='contributor.email', read_only=True)
    reviewed_by_email = serializers.EmailField(source='reviewed_by.email', read_only=True, default=None)

    class Meta:
        model = ContributionRequest
        fields = (
            'id',
            'group',
            'contributor_email',
            'reviewed_by_email',
            'amount',
            'currency',
            'payment_method',
            'status',
            'idempotency_key',
            'note',
            'decision_note',
            'created_at',
            'reviewed_at',
            'settled_at',
        )


class PaymentRequestSerializer(serializers.ModelSerializer):
    requested_by_email = serializers.EmailField(source='requested_by.email', read_only=True)
    reviewed_by_email = serializers.EmailField(source='reviewed_by.email', read_only=True, default=None)
    payment_reason_display = serializers.CharField(source='get_payment_reason_display', read_only=True)
    description = serializers.CharField(source='reason', read_only=True)

    class Meta:
        model = PaymentRequest
        fields = (
            'id',
            'group',
            'requested_by_email',
            'reviewed_by_email',
            'request_type',
            'recipient_name',
            'amount',
            'currency',
            'payment_reason',
            'payment_reason_display',
            'description',
            'reason',
            'payment_date',
            'receipt_reference',
            'status',
            'idempotency_key',
            'decision_note',
            'created_at',
            'reviewed_at',
            'settled_at',
        )


class NotificationSerializer(serializers.ModelSerializer):
    notification_type_display = serializers.CharField(
        source='get_notification_type_display', read_only=True
    )
    group_name = serializers.CharField(source='group.name', read_only=True, default=None)

    class Meta:
        model = Notification
        fields = (
            'id',
            'group',
            'group_name',
            'notification_type',
            'notification_type_display',
            'title',
            'message',
            'is_read',
            'action_url',
            'created_at',
            'read_at',
        )


class RecurringPaymentExecutionSerializer(serializers.ModelSerializer):
    transaction_ref = serializers.CharField(
        source='transaction.reference_code', read_only=True, default=None
    )

    class Meta:
        model = RecurringPaymentExecution
        fields = (
            'id',
            'scheduled_for',
            'status',
            'amount',
            'currency',
            'transaction_ref',
            'error_message',
            'executed_at',
        )


class RecurringPaymentSerializer(serializers.ModelSerializer):
    created_by_email = serializers.EmailField(source='created_by.email', read_only=True)
    frequency_display = serializers.CharField(source='get_frequency_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    executions = RecurringPaymentExecutionSerializer(many=True, read_only=True)

    class Meta:
        model = RecurringPayment
        fields = (
            'id',
            'group',
            'created_by_email',
            'title',
            'recipient_or_rail',
            'amount',
            'currency',
            'payment_reason',
            'description',
            'frequency',
            'frequency_display',
            'custom_interval_days',
            'start_date',
            'end_date',
            'next_run_date',
            'last_run_at',
            'status',
            'status_display',
            'failure_count',
            'last_failure_reason',
            'executions',
            'created_at',
        )


class GroupMessageSerializer(serializers.ModelSerializer):
    sender_email = serializers.EmailField(source='sender.email', read_only=True)
    sender_name = serializers.SerializerMethodField()

    class Meta:
        model = GroupMessage
        fields = ('id', 'group', 'sender_email', 'sender_name', 'body', 'created_at')

    def get_sender_name(self, obj):
        profile = getattr(obj.sender, 'profile', None)
        if profile and profile.full_name:
            return profile.full_name
        return obj.sender.get_full_name() or obj.sender.email
