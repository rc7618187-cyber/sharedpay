from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import (
    AuditLog,
    ContributionRequest,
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
    UserProfile,
)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ('email', 'username', 'platform_role', 'is_email_verified', 'mfa_enabled', 'is_active')
    list_filter = ('platform_role', 'is_email_verified', 'mfa_enabled', 'is_active')
    search_fields = ('email', 'username')
    ordering = ('email',)
    fieldsets = BaseUserAdmin.fieldsets + (
        ('Platform Governance', {'fields': ('platform_role', 'is_email_verified', 'mfa_enabled')}),
    )


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'user', 'default_currency', 'kyc_status', 'kyc_tier')
    list_filter = ('kyc_status', 'kyc_tier', 'default_currency')
    search_fields = ('full_name', 'user__email', 'phone_number')


@admin.register(Group)
class GroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'currency', 'status', 'owner', 'target_amount', 'created_at')
    list_filter = ('status', 'currency')
    search_fields = ('name', 'slug', 'owner__email')


@admin.register(GroupMembership)
class GroupMembershipAdmin(admin.ModelAdmin):
    list_display = ('group', 'user', 'role', 'status', 'joined_at')
    list_filter = ('role', 'status')
    search_fields = ('group__name', 'user__email')


@admin.register(GroupWallet)
class GroupWalletAdmin(admin.ModelAdmin):
    list_display = ('group', 'currency', 'available_balance', 'pending_balance', 'reserved_balance', 'status', 'version')
    list_filter = ('status', 'currency')
    search_fields = ('group__name',)


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ('reference_code', 'group', 'initiated_by', 'transaction_type', 'direction', 'amount', 'status', 'created_at')
    list_filter = ('transaction_type', 'direction', 'status', 'currency')
    search_fields = ('reference_code', 'idempotency_key', 'group__name', 'initiated_by__email')
    readonly_fields = ('id', 'created_at', 'settled_at')


@admin.register(ContributionRequest)
class ContributionRequestAdmin(admin.ModelAdmin):
    list_display = ('group', 'contributor', 'amount', 'payment_method', 'status', 'created_at')
    list_filter = ('status', 'payment_method', 'currency')
    search_fields = ('idempotency_key', 'contributor__email', 'group__name')


@admin.register(PaymentRequest)
class PaymentRequestAdmin(admin.ModelAdmin):
    list_display = ('recipient_name', 'group', 'requested_by', 'request_type', 'amount', 'status', 'created_at')
    list_filter = ('status', 'request_type', 'requires_platform_review')
    search_fields = ('recipient_name', 'idempotency_key', 'group__name', 'requested_by__email')


@admin.register(SpendingLimit)
class SpendingLimitAdmin(admin.ModelAdmin):
    list_display = ('group', 'auto_approve_limit', 'single_transaction_max', 'daily_payout_cap', 'required_admin_approvals', 'allow_self_approval')


@admin.register(RecurringPayment)
class RecurringPaymentAdmin(admin.ModelAdmin):
    list_display = ('title', 'group', 'direction', 'amount', 'frequency', 'next_run_date', 'status')
    list_filter = ('direction', 'frequency', 'status')


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ('title', 'recipient', 'notification_type', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read')
    search_fields = ('title', 'recipient__email')


@admin.register(GroupInvitation)
class GroupInvitationAdmin(admin.ModelAdmin):
    list_display = ('invited_email', 'group', 'assigned_role', 'status', 'expires_at')
    list_filter = ('status', 'assigned_role')
    search_fields = ('invited_email', 'group__name', 'token')


@admin.register(RecurringPaymentExecution)
class RecurringPaymentExecutionAdmin(admin.ModelAdmin):
    list_display = ('recurring_payment', 'scheduled_for', 'status', 'amount', 'currency', 'executed_at')
    list_filter = ('status', 'currency')
    search_fields = ('idempotency_key', 'recurring_payment__title')
    readonly_fields = ('id', 'executed_at')


@admin.register(GroupMessage)
class GroupMessageAdmin(admin.ModelAdmin):
    list_display = ('group', 'sender', 'created_at')
    list_filter = ('group',)
    search_fields = ('sender__email', 'body', 'group__name')
    readonly_fields = ('id', 'created_at')


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'actor', 'group', 'action', 'target_model', 'target_id')
    list_filter = ('action', 'target_model')
    search_fields = ('actor__email', 'target_id', 'action')
    readonly_fields = ('actor', 'group', 'action', 'target_model', 'target_id', 'before_state', 'after_state', 'ip_address', 'created_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions
