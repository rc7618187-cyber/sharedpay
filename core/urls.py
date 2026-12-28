from django.urls import path
from . import api_views, views

app_name = 'core'

urlpatterns = [
    # Public & Auth Pages
    path('', views.home, name='home'),
    path('login/', views.login_view, name='login'),
    path('login/2fa/', views.login_mfa_view, name='login-mfa'),
    path('register/', views.register_view, name='register'),
    path('logout/', views.logout_view, name='logout'),
    path('verify-email/<uidb64>/<token>/', views.verify_email_view, name='verify-email'),
    path('resend-verification/', views.resend_verification_view, name='resend-verification'),
    path('forgot-password/', views.forgot_password_view, name='forgot-password'),
    path('reset-password/<uidb64>/<token>/', views.reset_password_view, name='reset-password'),

    # Group Invitations
    path('invite/<str:token>/', views.accept_invite_view, name='accept-invite'),

    # Protected Workspace Pages
    path('dashboard/', views.user_dashboard, name='user-dashboard'),
    path('group/', views.group_dashboard, name='group-dashboard'),
    path('group-admin/', views.group_admin_controls_view, name='group-admin-controls'),
    path('wallet/', views.shared_wallet, name='shared-wallet'),
    path('wallet/export/', views.export_transactions_csv, name='export-wallet-csv'),
    path('contributions/', views.contributions_view, name='contributions'),
    path('payments/', views.payment_view, name='payments'),
    path('transfers/', views.transfers_view, name='transfers'),
    path('recurring-payments/', views.recurring_payments_view, name='recurring-payments'),
    path('notifications/', views.notifications_view, name='notifications'),
    path('chat/', views.group_chat_view, name='group-chat'),
    path('analytics/', views.analytics_dashboard_view, name='analytics'),
    path('analytics/export/csv/', views.export_monthly_report_csv, name='export-monthly-report-csv'),
    path('analytics/export/pdf/', views.export_monthly_report_pdf, name='export-monthly-report-pdf'),
    path('transactions/', views.transaction_history, name='transactions'),
    path('transactions/export/', views.export_transactions_csv, name='export-transactions-csv'),
    path('transactions/export/pdf/', views.export_transactions_pdf, name='export-transactions-pdf'),
    path('admin-portal/', views.admin_dashboard, name='admin-dashboard'),
    path('profile/', views.user_profile, name='profile'),
    path('profile/<uuid:user_id>/', views.manage_user_profile, name='manage-profile'),

    # Django REST Framework Endpoints
    path('api/health/', views.health_check, name='api-health'),
    path('api/groups/', api_views.api_groups, name='api-groups'),
    path('api/groups/join/', api_views.api_join_group, name='api-join-group'),
    path('api/groups/<uuid:group_id>/regenerate-code/', api_views.api_regenerate_invite_code, name='api-regenerate-code'),
    path('api/groups/<uuid:group_id>/members/<uuid:membership_id>/role/', api_views.api_update_member_role, name='api-update-member-role'),
    path('api/groups/<uuid:group_id>/members/<uuid:membership_id>/remove/', api_views.api_remove_member, name='api-remove-member'),
    path('api/groups/<uuid:group_id>/admin-controls/', api_views.api_group_admin_controls, name='api-group-admin-controls'),
    path('api/groups/<uuid:group_id>/admin-controls/limits/', api_views.api_group_admin_limits, name='api-group-admin-limits'),
    path('api/groups/<uuid:group_id>/admin-controls/members/<uuid:membership_id>/', api_views.api_group_admin_member_controls, name='api-group-admin-member-controls'),
    path('api/groups/<uuid:group_id>/admin-controls/freeze/', api_views.api_group_admin_freeze, name='api-group-admin-freeze'),
    path('api/groups/<uuid:group_id>/wallet/', api_views.api_group_wallet_summary, name='api-group-wallet'),
    path('api/groups/<uuid:group_id>/contributions/', api_views.api_group_contributions, name='api-group-contributions'),
    path('api/groups/<uuid:group_id>/contribution-approval-setting/', api_views.api_toggle_contribution_approval, name='api-toggle-contribution-approval'),
    path('api/contributions/<uuid:contribution_id>/decision/', api_views.api_contribution_decision, name='api-contribution-decision'),
    path('api/groups/<uuid:group_id>/deposit/', api_views.api_group_deposit, name='api-group-deposit'),
    path('api/groups/<uuid:group_id>/payments/', api_views.api_group_payments, name='api-group-payments'),
    path('api/transfers/', api_views.api_transfers, name='api-transfers'),
    path('api/payments/<uuid:payment_id>/decision/', api_views.api_payment_decision, name='api-payment-decision'),
    path('api/groups/<uuid:group_id>/recurring-payments/', api_views.api_group_recurring_payments, name='api-group-recurring-payments'),
    path('api/groups/<uuid:group_id>/recurring-payments/run-due/', api_views.api_run_group_recurring_payments, name='api-run-group-recurring-payments'),
    path('api/recurring-payments/<uuid:recurring_id>/status/', api_views.api_recurring_payment_status, name='api-recurring-payment-status'),
    path('api/groups/<uuid:group_id>/transactions/', api_views.api_group_transactions, name='api-group-transactions'),
    path('api/groups/<uuid:group_id>/analytics/', api_views.api_group_analytics, name='api-group-analytics'),
    path('api/transactions/<uuid:tx_id>/reverse/', api_views.api_reverse_transaction, name='api-reverse-transaction'),
    path('api/notifications/', api_views.api_notifications, name='api-notifications'),
    path('api/notifications/mark-all-read/', api_views.api_notifications_mark_all_read, name='api-notifications-mark-all-read'),
    path('api/notifications/<uuid:notif_id>/read/', api_views.api_notification_read, name='api-notification-read'),
    path('api/groups/<uuid:group_id>/announcements/', api_views.api_group_announcement, name='api-group-announcement'),
    path('api/groups/<uuid:group_id>/chat/', api_views.api_group_chat, name='api-group-chat'),
    path('api/cron/process-recurring/', api_views.api_vercel_cron_process_recurring, name='api-cron-process-recurring'),
]
