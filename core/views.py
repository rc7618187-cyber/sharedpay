import csv
import io
import json
import time
import uuid
from datetime import date
from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import connections
from django.db.models import Q, Sum
from django.db.utils import OperationalError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.http import require_POST
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .security import get_client_ip, rate_limit_post

from .forms import (
    AccountSettingsForm,
    CreateGroupForm,
    DepositForm,
    ForgotPasswordForm,
    GroupAnnouncementForm,
    InternalTransferForm,
    InviteMemberForm,
    JoinGroupForm,
    LoginForm,
    MemberPaymentControlForm,
    MfaCodeForm,
    PasswordUpdateForm,
    PaymentRequestForm,
    ProfileUpdateForm,
    RecurringPaymentForm,
    RegistrationForm,
    ResendVerificationForm,
    ResetPasswordForm,
    SpendingLimitForm,
)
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
from .services import (
    DuplicateTransactionError,
    InsufficientFundsError,
    accept_group_invitation,
    approve_contribution_request,
    approve_payment_request,
    assign_group_admin,
    clear_pending_contribution,
    create_group_announcement,
    create_group_with_wallet,
    create_recurring_payment,
    deposit_to_group_wallet,
    execute_internal_transfer,
    get_group_analytics_report,
    get_group_member_spending,
    get_group_wallet_summary,
    invite_member_to_group,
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
    revoke_other_user_sessions,
    send_upcoming_recurring_payment_notifications,
    set_contribution_approval_required,
    set_member_payment_controls,
    submit_payment_request,
    toggle_group_wallet_freeze,
    toggle_wallet_freeze,
    update_group_spending_limit,
    update_member_role,
    update_recurring_payment_status,
)
from .mfa import build_totp_qr_svg, generate_mfa_secret, get_totp_uri, verify_totp_code
from .tokens import email_verification_token


def _get_client_ip(request):
    return get_client_ip(request)


def _parse_uuid(value):
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None


def _get_object_or_404_uuid(model, raw_pk, **filters):
    parsed = _parse_uuid(raw_pk)
    if parsed is None:
        raise Http404('Resource not found.')
    return get_object_or_404(model, pk=parsed, **filters)


def _csv_safe_cell(value):
    """Prevent spreadsheet formula injection in CSV exports."""
    if value is None:
        return ''
    text = str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return f"'{text}"
    return text


def _send_verification_email(request, user):
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_verification_token.make_token(user)
    verify_url = request.build_absolute_uri(
        reverse('core:verify-email', kwargs={'uidb64': uidb64, 'token': token})
    )
    subject = 'Verify your SharePay email address'
    message = (
        f'Hello {user.first_name or user.email},\n\n'
        f'Please verify your email address to activate your SharePay account (Share Money. Manage Together.):\n'
        f'{verify_url}\n\n'
        f'This link expires in 24 hours. If you did not create this account, you can ignore this email.'
    )
    send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def _send_password_reset_email(request, user):
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    reset_url = request.build_absolute_uri(
        reverse('core:reset-password', kwargs={'uidb64': uidb64, 'token': token})
    )
    subject = 'Reset your SharePay password'
    message = (
        f'Hello {user.first_name or user.email},\n\n'
        f'We received a request to reset your SharePay password. Use the link below:\n'
        f'{reset_url}\n\n'
        f'This link expires in 24 hours. If you did not request a password reset, no action is needed.'
    )
    send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def verified_login_required(view_func):
    """Require an active authenticated session."""
    return login_required(view_func)


def _is_authorized_admin(user):
    return (
        user.is_superuser
        or user.is_staff
        or user.platform_role
        in {User.PlatformRole.PLATFORM_ADMIN, User.PlatformRole.SUPER_ADMIN}
    )


def platform_admin_required(view_func):
    """Restrict access to Platform Admins / Super Admins / staff."""

    @verified_login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not _is_authorized_admin(request.user):
            raise PermissionDenied('Platform Administrator privileges required.')
        return view_func(request, *args, **kwargs)

    return _wrapped


def home(request):
    """Render the public fintech landing page."""
    return render(request, 'core/home.html', {'active_page': 'home'})


def _complete_user_login(request, user, *, remember_me=False, next_url='', mfa_verified=False):
    login(request, user)
    if remember_me:
        request.session.set_expiry(settings.SESSION_COOKIE_AGE)
    else:
        request.session.set_expiry(0)

    AuditLog.objects.create(
        actor=user,
        action='USER_LOGIN',
        target_model='User',
        target_id=str(user.id),
        after_state={'mfa_verified': bool(mfa_verified)},
        ip_address=_get_client_ip(request),
    )
    messages.success(request, f'Welcome back, {user.first_name or user.email}.')

    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect('core:user-dashboard')


def _clear_pending_mfa_session(session):
    for key in (
        'pending_mfa_user_id',
        'pending_mfa_remember_me',
        'pending_mfa_next',
        'pending_mfa_expires_at',
        'pending_mfa_attempts',
    ):
        session.pop(key, None)


@rate_limit_post('auth_login', limit=15, window_seconds=60)
def login_view(request):
    """Authenticate user with email, password, session expiry, and optional TOTP MFA challenge."""
    if request.user.is_authenticated:
        return redirect('core:user-dashboard')

    next_url = request.POST.get('next') or request.GET.get('next', '')
    form = LoginForm(request=request, data=request.POST or None)

    if request.method == 'POST':
        if form.is_valid():
            user = form.get_user()
            remember_me = bool(form.cleaned_data.get('remember_me'))
            if user.mfa_enabled and user.mfa_secret:
                request.session.cycle_key()
                request.session['pending_mfa_user_id'] = str(user.pk)
                request.session['pending_mfa_remember_me'] = remember_me
                request.session['pending_mfa_next'] = next_url
                request.session['pending_mfa_expires_at'] = time.time() + 300
                request.session['pending_mfa_attempts'] = 0
                AuditLog.objects.create(
                    actor=user,
                    action='USER_LOGIN_MFA_CHALLENGED',
                    target_model='User',
                    target_id=str(user.id),
                    ip_address=_get_client_ip(request),
                )
                return redirect('core:login-mfa')
            return _complete_user_login(
                request,
                user,
                remember_me=remember_me,
                next_url=next_url,
                mfa_verified=False,
            )
        else:
            AuditLog.objects.create(
                action='USER_LOGIN_FAILED',
                target_model='User',
                target_id=(request.POST.get('username') or request.POST.get('email') or 'unknown')[:64],
                ip_address=_get_client_ip(request),
            )

    return render(
        request,
        'core/login.html',
        {
            'active_page': 'login',
            'form': form,
            'next': next_url,
        },
    )


@rate_limit_post('auth_mfa', limit=10, window_seconds=60)
def login_mfa_view(request):
    """Verify 6-digit TOTP authenticator code to finish signing in MFA-protected accounts."""
    if request.user.is_authenticated:
        return redirect('core:user-dashboard')

    if request.GET.get('cancel') == '1' or request.POST.get('action') == 'cancel':
        _clear_pending_mfa_session(request.session)
        return redirect('core:login')

    pending_uid = request.session.get('pending_mfa_user_id')
    expires_at = request.session.get('pending_mfa_expires_at', 0)
    if not pending_uid or time.time() > float(expires_at or 0):
        _clear_pending_mfa_session(request.session)
        messages.warning(request, 'Your two-factor verification session expired. Please sign in again.')
        return redirect('core:login')

    user = User.objects.filter(pk=pending_uid, is_active=True).first()
    if not user or not user.mfa_enabled or not user.mfa_secret:
        _clear_pending_mfa_session(request.session)
        return redirect('core:login')

    form = MfaCodeForm(data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        attempts = int(request.session.get('pending_mfa_attempts', 0))
        if verify_totp_code(user.mfa_secret, form.cleaned_data['code'], user_id=user.pk):
            remember_me = bool(request.session.get('pending_mfa_remember_me', False))
            next_url = request.session.get('pending_mfa_next', '')
            _clear_pending_mfa_session(request.session)
            return _complete_user_login(
                request,
                user,
                remember_me=remember_me,
                next_url=next_url,
                mfa_verified=True,
            )

        attempts += 1
        request.session['pending_mfa_attempts'] = attempts
        AuditLog.objects.create(
            actor=user,
            action='USER_MFA_FAILED',
            target_model='User',
            target_id=str(user.id),
            after_state={'attempts': attempts},
            ip_address=_get_client_ip(request),
        )
        if attempts >= 5:
            _clear_pending_mfa_session(request.session)
            messages.error(request, 'Too many invalid authenticator codes. Please sign in again.')
            return redirect('core:login')
        form.add_error('code', 'Invalid or already-used authenticator code. Please try the current 6-digit code.')

    return render(
        request,
        'core/login_mfa.html',
        {'active_page': 'login', 'form': form, 'mfa_email': user.email},
    )


@rate_limit_post('auth_register', limit=15, window_seconds=60)
def register_view(request):
    """Register a new user + UserProfile and sign them in immediately."""
    if request.user.is_authenticated:
        return redirect('core:user-dashboard')

    form = RegistrationForm(data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save(ip_address=_get_client_ip(request))
        login(request, user)
        AuditLog.objects.create(
            actor=user,
            action='USER_LOGIN',
            target_model='User',
            target_id=str(user.id),
            ip_address=_get_client_ip(request),
        )
        messages.success(
            request,
            f'Welcome to SharePay, {user.first_name or user.email}! Your account is ready.',
        )
        return redirect('core:user-dashboard')

    return render(
        request,
        'core/register.html',
        {
            'active_page': 'register',
            'form': form,
        },
    )


@require_POST
def logout_view(request):
    """Terminate the authenticated session safely via POST."""
    if request.user.is_authenticated:
        AuditLog.objects.create(
            actor=request.user,
            action='USER_LOGOUT',
            target_model='User',
            target_id=str(request.user.id),
            ip_address=_get_client_ip(request),
        )
    logout(request)
    messages.info(request, 'You have been signed out securely.')
    return redirect('core:login')


def verify_email_view(request, uidb64, token):
    """Validate email verification link and mark the user's email as verified."""
    verified = False
    user = None
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is not None and email_verification_token.check_token(user, token):
        if not user.is_email_verified:
            user.is_email_verified = True
            user.save(update_fields=['is_email_verified', 'updated_at'])
            AuditLog.objects.create(
                actor=user,
                action='EMAIL_VERIFIED',
                target_model='User',
                target_id=str(user.id),
                ip_address=_get_client_ip(request),
            )
        verified = True

    return render(
        request,
        'core/verify_email.html',
        {
            'verified': verified,
            'verified_user': user if verified else None,
        },
    )


@rate_limit_post('auth_resend', limit=10, window_seconds=60)
def resend_verification_view(request):
    """Allow an unverified user to request a fresh email verification link."""
    form = ResendVerificationForm(data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        email = form.cleaned_data['email']
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user and not user.is_email_verified:
            _send_verification_email(request, user)
        messages.info(
            request,
            'If an unverified account matches that email, a fresh verification link has been sent.',
        )
        return redirect('core:login')

    return render(request, 'core/resend_verification.html', {'form': form})


@rate_limit_post('auth_forgot', limit=10, window_seconds=60)
def forgot_password_view(request):
    """Send password reset email without disclosing account existence."""
    form = ForgotPasswordForm(data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        email = form.cleaned_data['email']
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user is not None:
            _send_password_reset_email(request, user)
            AuditLog.objects.create(
                actor=user,
                action='PASSWORD_RESET_REQUESTED',
                target_model='User',
                target_id=str(user.id),
                ip_address=_get_client_ip(request),
            )
        messages.success(
            request,
            'If an account exists for that email address, password reset instructions have been sent.',
        )
        return redirect('core:login')

    return render(request, 'core/forgot_password.html', {'form': form})


@rate_limit_post('auth_reset', limit=10, window_seconds=60)
def reset_password_view(request, uidb64, token):
    """Validate password reset token and allow setting a new password."""
    user = None
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid, is_active=True)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    valid_link = user is not None and default_token_generator.check_token(user, token)
    if not valid_link:
        return render(
            request,
            'core/reset_password.html',
            {'valid_link': False, 'form': None},
        )

    form = ResetPasswordForm(user=user, data=request.POST or None)
    if request.method == 'POST':
        if form.is_valid():
            form.save()
            revoke_other_user_sessions(user=user)
            AuditLog.objects.create(
                actor=user,
                action='PASSWORD_RESET_COMPLETED',
                target_model='User',
                target_id=str(user.id),
                ip_address=_get_client_ip(request),
            )
            messages.success(request, 'Your password has been reset. You may now sign in.')
            return redirect('core:login')
        messages.error(request, 'Password reset failed. Please review the highlighted errors below.')

    return render(
        request,
        'core/reset_password.html',
        {'valid_link': True, 'form': form},
    )


def _get_user_memberships(user):
    return (
        GroupMembership.objects.filter(
            user=user,
            status=GroupMembership.Status.ACTIVE,
        )
        .select_related('group', 'group__wallet', 'group__spending_limit')
        .order_by('-joined_at')
    )


def _resolve_active_group(request, memberships):
    group_id = request.GET.get('group') or request.POST.get('group_id')
    if group_id:
        parsed_gid = _parse_uuid(group_id)
        if not parsed_gid:
            raise PermissionDenied('Invalid group identifier.')
        match = memberships.filter(group_id=parsed_gid).first()
        if not match:
            raise PermissionDenied('You do not have access to the requested group.')
        return match.group, match
    first = memberships.first()
    return (first.group, first) if first else (None, None)


@verified_login_required
def accept_invite_view(request, token):
    """Accept a GroupInvitation link for the authenticated user."""
    try:
        membership = accept_group_invitation(token=token, user=request.user)
        messages.success(request, f'You have joined {membership.group.name} as {membership.get_role_display()}.')
        return redirect(f"{reverse('core:group-dashboard')}?group={membership.group_id}")
    except PermissionDenied as exc:
        messages.error(request, str(exc))
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
    return redirect('core:user-dashboard')


@verified_login_required
@rate_limit_post('dashboard_web', limit=40, window_seconds=60)
def user_dashboard(request):
    """Render and handle actions on the User Dashboard from PostgreSQL."""
    memberships = _get_user_memberships(request.user)
    group_form = CreateGroupForm()
    join_form = JoinGroupForm()

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create_group':
            group_form = CreateGroupForm(data=request.POST)
            if group_form.is_valid():
                cd = group_form.cleaned_data
                new_group = create_group_with_wallet(
                    owner=request.user,
                    name=cd['name'],
                    currency=cd['currency'],
                    description=cd.get('description', ''),
                    target_amount=cd.get('target_amount') or Decimal('0.0000'),
                    max_members=cd.get('max_members') or 10,
                    auto_approve_limit=cd['auto_approve_limit'],
                )
                messages.success(
                    request,
                    f'Group "{new_group.name}" created with invitation code {new_group.invitation_code}.',
                )
                return redirect(f"{reverse('core:group-dashboard')}?group={new_group.id}")
            else:
                messages.error(request, 'Please check group capacity (2-10 members) and form fields.')
        elif action == 'join_group':
            join_form = JoinGroupForm(data=request.POST)
            if join_form.is_valid():
                try:
                    joined = join_group_by_code(
                        invitation_code=join_form.cleaned_data['invitation_code'],
                        user=request.user,
                    )
                    messages.success(request, f'You have joined "{joined.group.name}"!')
                    return redirect(f"{reverse('core:group-dashboard')}?group={joined.group_id}")
                except (ValidationError, PermissionDenied) as exc:
                    messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
            else:
                messages.error(request, 'Please enter a valid group invitation code.')
        elif action in ('approve_payment', 'reject_payment'):
            pay_req = _get_object_or_404_uuid(PaymentRequest, request.POST.get('payment_request_id'))
            try:
                if action == 'approve_payment':
                    approve_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.success(request, f'Approved payment to {pay_req.recipient_name}.')
                else:
                    reject_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.warning(request, f'Rejected payment to {pay_req.recipient_name}; funds released.')
            except (PermissionDenied, InsufficientFundsError, ValidationError) as exc:
                messages.error(request, str(exc))
            return redirect('core:user-dashboard')

    group_ids = [m.group_id for m in memberships]
    total_pooled = (
        GroupWallet.objects.filter(group_id__in=group_ids).aggregate(total=Sum('available_balance'))['total']
        or Decimal('0.00')
    )
    user_contributed = (
        ContributionRequest.objects.filter(
            contributor=request.user,
            status=ContributionRequest.Status.SETTLED,
        ).aggregate(total=Sum('amount'))['total']
        or Decimal('0.00')
    )

    admin_group_ids = [
        m.group_id
        for m in memberships
        if m.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    ]
    pending_approvals = (
        PaymentRequest.objects.filter(
            group_id__in=admin_group_ids,
            status=PaymentRequest.Status.PENDING_GROUP_APPROVAL,
        )
        .select_related('group', 'requested_by')
        .order_by('-created_at')[:10]
    )
    unread_notifications = Notification.objects.filter(recipient=request.user, is_read=False)[:5]
    recent_timeline = (
        Transaction.objects.filter(group_id__in=group_ids)
        .select_related('group', 'initiated_by')
        .order_by('-created_at')[:6]
    )

    return render(
        request,
        'core/user_dashboard.html',
        {
            'active_page': 'dashboard',
            'memberships': memberships,
            'total_pooled': total_pooled,
            'user_contributed': user_contributed,
            'pending_approvals': pending_approvals,
            'pending_approval_count': len(pending_approvals),
            'group_form': group_form,
            'join_form': join_form,
            'unread_notifications': unread_notifications,
            'recent_timeline': recent_timeline,
        },
    )


@verified_login_required
@rate_limit_post('group_web', limit=40, window_seconds=60)
def group_dashboard(request):
    """Render and manage a specific Group, its members, invitations, and spending rules."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)

    invite_form = InviteMemberForm()
    rules_form = None
    last_invite_url = None

    if active_group:
        limit, _ = SpendingLimit.objects.get_or_create(group=active_group)
        rules_form = SpendingLimitForm(
            initial={
                'auto_approve_limit': limit.auto_approve_limit,
                'single_transaction_max': limit.single_transaction_max,
                'daily_payout_cap': limit.daily_payout_cap,
                'monthly_payout_cap': limit.monthly_payout_cap,
                'required_admin_approvals': limit.required_admin_approvals,
                'allow_self_approval': limit.allow_self_approval,
            }
        )

    if request.method == 'POST' and active_group:
        action = request.POST.get('action')
        if action == 'invite_member':
            invite_form = InviteMemberForm(data=request.POST)
            if invite_form.is_valid():
                try:
                    inv = invite_member_to_group(
                        group=active_group,
                        invited_by=request.user,
                        invited_email=invite_form.cleaned_data['invited_email'],
                        assigned_role=invite_form.cleaned_data['assigned_role'],
                    )
                    invite_link = request.build_absolute_uri(
                        reverse('core:accept-invite', kwargs={'token': inv.token})
                    )
                    send_mail(
                        f'You are invited to {active_group.name} on SharePay',
                        f'Accept your invitation here:\n{invite_link}',
                        settings.DEFAULT_FROM_EMAIL,
                        [inv.invited_email],
                        fail_silently=True,
                    )
                    last_invite_url = invite_link
                    messages.success(request, f'Invitation sent to {inv.invited_email}.')
                    invite_form = InviteMemberForm()
                except (PermissionDenied, ValidationError) as exc:
                    messages.error(request, str(exc))
            else:
                messages.error(request, 'Please provide a valid email address and role for the invitation.')
        elif action == 'regenerate_code':
            try:
                new_code = regenerate_invitation_code(group=active_group, actor=request.user)
                messages.success(request, f'Generated new group invitation code: {new_code}')
                return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
            except PermissionDenied as exc:
                messages.error(request, str(exc))
        elif action == 'revoke_invitation':
            inv = _get_object_or_404_uuid(
                GroupInvitation,
                request.POST.get('invitation_id'),
                group=active_group,
            )
            try:
                revoked = revoke_group_invitation(
                    group=active_group,
                    actor=request.user,
                    invitation=inv,
                )
                messages.warning(request, f'Revoked pending invitation for {revoked.invited_email}.')
                return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
        elif action == 'assign_admin':
            target_membership = _get_object_or_404_uuid(
                GroupMembership,
                request.POST.get('membership_id'),
                group=active_group,
            )
            try:
                assign_group_admin(
                    group=active_group,
                    actor=request.user,
                    target_membership=target_membership,
                )
                messages.success(
                    request,
                    f'{target_membership.user.email} is now the designated Group Administrator.',
                )
                return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
        elif action == 'update_member_role':
            target_membership = _get_object_or_404_uuid(
                GroupMembership,
                request.POST.get('membership_id'),
                group=active_group,
            )
            new_role = request.POST.get('role', '').upper()
            try:
                update_member_role(
                    group=active_group,
                    actor=request.user,
                    target_membership=target_membership,
                    new_role=new_role,
                )
                messages.success(
                    request,
                    f'Updated {target_membership.user.email} role to {new_role}.',
                )
                return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
        elif action == 'remove_member':
            target_membership = _get_object_or_404_uuid(
                GroupMembership,
                request.POST.get('membership_id'),
                group=active_group,
            )
            try:
                remove_group_member(
                    group=active_group,
                    actor=request.user,
                    target_membership=target_membership,
                )
                messages.warning(request, f'Removed {target_membership.user.email} from {active_group.name}.')
                return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
        elif action == 'update_rules':
            rules_form = SpendingLimitForm(data=request.POST)
            if rules_form.is_valid():
                cd = rules_form.cleaned_data
                try:
                    update_group_spending_limit(
                        group=active_group,
                        actor=request.user,
                        auto_approve_limit=cd['auto_approve_limit'],
                        single_transaction_max=cd['single_transaction_max'],
                        daily_payout_cap=cd['daily_payout_cap'],
                        weekly_payout_cap=cd.get('weekly_payout_cap'),
                        monthly_payout_cap=cd['monthly_payout_cap'],
                        required_admin_approvals=cd['required_admin_approvals'],
                        allow_self_approval=cd['allow_self_approval'],
                    )
                    messages.success(request, 'Group spending rules updated.')
                    return redirect(f"{reverse('core:group-dashboard')}?group={active_group.id}")
                except (PermissionDenied, ValidationError) as exc:
                    messages.error(request, str(exc))

    member_rows = []
    pending_invites = []
    designated_admin = None
    goal_percent = 0
    if active_group:
        wallet = active_group.wallet
        if active_group.target_amount > 0:
            goal_percent = min(
                100,
                int((wallet.available_balance / active_group.target_amount) * 100),
            )

        roster = (
            GroupMembership.objects.filter(
                group=active_group,
                status=GroupMembership.Status.ACTIVE,
            )
            .select_related('user', 'user__profile')
            .order_by('joined_at')
        )
        designated_admin = roster.filter(role=GroupMembership.Role.ADMIN).first()
        contrib_by_user = dict(
            ContributionRequest.objects.filter(
                group=active_group,
                status=ContributionRequest.Status.SETTLED,
            )
            .values('contributor_id')
            .annotate(total=Sum('amount'))
            .values_list('contributor_id', 'total')
        )
        total_pool_contrib = sum(contrib_by_user.values()) or Decimal('0.00')
        for m in roster:
            contributed = contrib_by_user.get(m.user_id, Decimal('0.00'))
            share_pct = (
                round((contributed / total_pool_contrib) * 100, 1)
                if total_pool_contrib > 0
                else Decimal('0.0')
            )
            member_rows.append(
                {
                    'membership': m,
                    'contributed': contributed,
                    'share_pct': share_pct,
                }
            )
        pending_invites = GroupInvitation.objects.filter(
            group=active_group,
            status=GroupInvitation.Status.PENDING,
        ).order_by('-created_at')

    return render(
        request,
        'core/group_dashboard.html',
        {
            'active_page': 'group',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'member_rows': member_rows,
            'pending_invites': pending_invites,
            'goal_percent': goal_percent,
            'invite_form': invite_form,
            'rules_form': rules_form,
            'last_invite_url': last_invite_url,
            'designated_admin': designated_admin,
            'is_owner': bool(my_membership and my_membership.role == GroupMembership.Role.OWNER),
            'can_manage_group': bool(
                my_membership and my_membership.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
            ),
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def group_admin_controls_view(request):
    """
    Unified Group Administrator console (OWNER or ADMIN only; 403 for MEMBER/VIEWER).
    Covers all 10 group admin controls: daily/weekly/monthly limits, individual member
    limits, member payment enable/disable, contribution approval toggle, payment
    approvals, member spending analytics, transaction freeze, and member management.
    """
    memberships = _get_user_memberships(request.user)
    admin_memberships = memberships.filter(
        role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN]
    )
    requested_group_id = request.GET.get('group') or request.POST.get('group_id')
    if requested_group_id:
        active_membership = memberships.filter(group_id=requested_group_id).first()
        if not active_membership or active_membership.role not in {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
        }:
            raise PermissionDenied(
                'Only Group Owners or Group Administrators can access Group Admin Controls.'
            )
        active_group = active_membership.group
    else:
        first_admin = admin_memberships.first()
        if memberships.exists() and not first_admin:
            raise PermissionDenied(
                'Only Group Owners or Group Administrators can access Group Admin Controls.'
            )
        active_group = first_admin.group if first_admin else None
        active_membership = first_admin

    if request.method == 'POST' and active_group:
        action = request.POST.get('action')
        redirect_url = f"{reverse('core:group-admin-controls')}?group={active_group.id}"

        if action == 'update_group_limits':
            form = SpendingLimitForm(data=request.POST)
            if form.is_valid():
                cd = form.cleaned_data
                update_group_spending_limit(
                    group=active_group,
                    actor=request.user,
                    auto_approve_limit=cd['auto_approve_limit'],
                    single_transaction_max=cd['single_transaction_max'],
                    daily_payout_cap=cd['daily_payout_cap'],
                    weekly_payout_cap=cd.get('weekly_payout_cap'),
                    monthly_payout_cap=cd['monthly_payout_cap'],
                    required_admin_approvals=cd['required_admin_approvals'],
                    allow_self_approval=cd['allow_self_approval'],
                    member_payments_enabled=cd['member_payments_enabled'],
                    require_contribution_approval=cd['require_contribution_approval'],
                )
                messages.success(request, 'Group spending limits and toggles updated.')
                return redirect(redirect_url)
            messages.error(request, 'Please provide valid non-negative limit values.')

        elif action == 'update_member_controls':
            m_form = MemberPaymentControlForm(data=request.POST)
            if m_form.is_valid():
                cd = m_form.cleaned_data
                target_m = _get_object_or_404_uuid(
                    GroupMembership,
                    cd['membership_id'],
                    group=active_group,
                )
                try:
                    set_member_payment_controls(
                        group=active_group,
                        actor=request.user,
                        target_membership=target_m,
                        individual_spending_limit=cd.get('individual_spending_limit'),
                        can_make_payments=cd['can_make_payments'],
                    )
                    messages.success(
                        request,
                        f'Updated spending limit and payment access for {target_m.user.email}.',
                    )
                except (PermissionDenied, ValidationError) as exc:
                    messages.error(request, str(exc))
                return redirect(redirect_url)
            messages.error(request, 'Please check member payment control inputs.')

        elif action == 'toggle_group_freeze':
            try:
                wallet = toggle_group_wallet_freeze(
                    group=active_group,
                    actor=request.user,
                    reason=request.POST.get('reason', 'Group Admin freeze toggle'),
                )
                messages.warning(
                    request,
                    f'Group transactions are now {wallet.status} for {active_group.name}.',
                )
            except (PermissionDenied, ValidationError) as exc:
                messages.error(request, str(exc))
            return redirect(redirect_url)

        elif action in ('approve_payment', 'reject_payment'):
            pay_req = _get_object_or_404_uuid(
                PaymentRequest,
                request.POST.get('payment_request_id'),
                group=active_group,
            )
            try:
                if action == 'approve_payment':
                    approve_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.success(request, f'Approved payment to {pay_req.recipient_name}.')
                else:
                    reject_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.warning(request, f'Rejected payment to {pay_req.recipient_name}.')
            except (PermissionDenied, InsufficientFundsError, ValidationError) as exc:
                messages.error(request, str(exc))
            return redirect(redirect_url)

    spending_rows = []
    pending_payments = []
    limit = None
    if active_group:
        limit, _ = SpendingLimit.objects.get_or_create(group=active_group)
        spending_rows = get_group_member_spending(group=active_group, actor=request.user)
        pending_payments = (
            PaymentRequest.objects.filter(
                group=active_group,
                status=PaymentRequest.Status.PENDING_GROUP_APPROVAL,
            )
            .select_related('requested_by')
            .order_by('-created_at')
        )

    return render(
        request,
        'core/group_admin_controls.html',
        {
            'active_page': 'group_admin',
            'admin_memberships': admin_memberships,
            'active_group': active_group,
            'my_membership': active_membership,
            'limit': limit,
            'spending_rows': spending_rows,
            'pending_payments': pending_payments,
            'is_owner': bool(
                active_membership and active_membership.role == GroupMembership.Role.OWNER
            ),
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def shared_wallet(request):
    """Display Shared Wallet backend-computed summary, demo balance, and handle authorized deposits."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    deposit_form = DepositForm(initial={'idempotency_key': str(uuid.uuid4())})

    if request.method == 'POST' and active_group:
        if my_membership.role not in {
            GroupMembership.Role.OWNER,
            GroupMembership.Role.ADMIN,
            GroupMembership.Role.MEMBER,
        }:
            raise PermissionDenied('Read-only Viewers cannot initiate wallet transactions.')

        deposit_form = DepositForm(data=request.POST)
        if deposit_form.is_valid():
            cd = deposit_form.cleaned_data
            try:
                contrib = deposit_to_group_wallet(
                    group=active_group,
                    user=request.user,
                    amount=cd['amount'],
                    idempotency_key=cd['idempotency_key'],
                    payment_method=cd['payment_method'],
                    note=cd.get('note', ''),
                    settle_immediately=(cd['payment_method'] != 'ACH'),
                )
                if contrib.status == ContributionRequest.Status.PENDING_APPROVAL:
                    messages.info(
                        request,
                        f'Contribution request of {contrib.amount:.2f} {contrib.currency} submitted and awaiting Group Admin approval.',
                    )
                else:
                    messages.success(
                        request,
                        f'Demo deposit of {contrib.amount:.2f} {contrib.currency} recorded ({contrib.get_status_display()}).',
                    )
                return redirect(f"{reverse('core:shared-wallet')}?group={active_group.id}")
            except (DuplicateTransactionError, ValidationError) as exc:
                messages.error(request, str(exc))
        else:
            messages.error(request, 'Please enter a valid positive deposit amount and payment method.')

    wallet_summary = None
    wallet_transactions = []
    member_contributions = []
    if active_group:
        wallet_summary = get_group_wallet_summary(group=active_group, user=request.user)
        wallet_transactions = (
            Transaction.objects.filter(group=active_group)
            .select_related('initiated_by')
            .order_by('-created_at')[:15]
        )
        roster = GroupMembership.objects.filter(
            group=active_group,
            status=GroupMembership.Status.ACTIVE,
        ).select_related('user', 'user__profile')
        per_member_target = (
            (active_group.target_amount / max(1, roster.count()))
            if active_group.target_amount > 0
            else Decimal('1000.00')
        )
        contrib_map = dict(
            ContributionRequest.objects.filter(
                group=active_group,
                status=ContributionRequest.Status.SETTLED,
            )
            .values('contributor_id')
            .annotate(total=Sum('amount'))
            .values_list('contributor_id', 'total')
        )
        for m in roster:
            amt = contrib_map.get(m.user_id, Decimal('0.00'))
            pct = min(100, int((amt / per_member_target) * 100)) if per_member_target > 0 else 0
            member_contributions.append(
                {
                    'name': getattr(m.user, 'profile', None).full_name if hasattr(m.user, 'profile') else m.user.email,
                    'amount': amt,
                    'target': per_member_target,
                    'percent': pct,
                }
            )

    return render(
        request,
        'core/shared_wallet.html',
        {
            'active_page': 'wallet',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'wallet_summary': wallet_summary,
            'deposit_form': deposit_form,
            'wallet_transactions': wallet_transactions,
            'member_contributions': member_contributions,
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def contributions_view(request):
    """Manage group contribution requests, admin approval toggle, pending queue, and history."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    deposit_form = DepositForm(initial={'idempotency_key': str(uuid.uuid4())})

    if request.method == 'POST' and active_group:
        action = request.POST.get('action')

        if action == 'request_contribution':
            if my_membership.role not in {
                GroupMembership.Role.OWNER,
                GroupMembership.Role.ADMIN,
                GroupMembership.Role.MEMBER,
            }:
                raise PermissionDenied('Read-only Viewers cannot request contributions.')
            deposit_form = DepositForm(data=request.POST)
            if deposit_form.is_valid():
                cd = deposit_form.cleaned_data
                try:
                    contrib = deposit_to_group_wallet(
                        group=active_group,
                        user=request.user,
                        amount=cd['amount'],
                        idempotency_key=cd['idempotency_key'],
                        payment_method=cd['payment_method'],
                        note=cd.get('note', ''),
                        settle_immediately=(cd['payment_method'] != 'ACH'),
                    )
                    if contrib.status == ContributionRequest.Status.PENDING_APPROVAL:
                        messages.info(
                            request,
                            f'Contribution request ({contrib.amount:.2f} {contrib.currency}) submitted for Group Admin approval.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Contribution ({contrib.amount:.2f} {contrib.currency}) approved and credited to the demo wallet.',
                        )
                    return redirect(f"{reverse('core:contributions')}?group={active_group.id}")
                except (DuplicateTransactionError, ValidationError) as exc:
                    messages.error(request, str(exc))
            else:
                messages.error(request, 'Please enter a valid positive contribution amount and payment method.')

        elif action in ('approve_contribution', 'reject_contribution'):
            contrib = _get_object_or_404_uuid(
                ContributionRequest,
                request.POST.get('contribution_id'),
                group=active_group,
            )
            decision_note = request.POST.get('decision_note', '').strip()
            try:
                if action == 'approve_contribution':
                    approve_contribution_request(
                        contribution_request=contrib,
                        reviewer=request.user,
                        decision_note=decision_note,
                    )
                    messages.success(
                        request,
                        f'Approved {contrib.amount:.2f} {contrib.currency} contribution from {contrib.contributor.email}.',
                    )
                else:
                    reject_contribution_request(
                        contribution_request=contrib,
                        reviewer=request.user,
                        decision_note=decision_note,
                    )
                    messages.warning(
                        request,
                        f'Rejected contribution request from {contrib.contributor.email}. Wallet balance unchanged.',
                    )
                return redirect(f"{reverse('core:contributions')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                if isinstance(exc, PermissionDenied):
                    raise
                messages.error(request, str(exc))

        elif action == 'clear_ach_contribution':
            contrib = _get_object_or_404_uuid(
                ContributionRequest,
                request.POST.get('contribution_id'),
                group=active_group,
            )
            decision_note = request.POST.get('decision_note', '').strip()
            try:
                clear_pending_contribution(
                    contribution_request=contrib,
                    actor=request.user,
                    decision_note=decision_note,
                )
                messages.success(
                    request,
                    f'Pending ACH deposit ({contrib.amount:.2f} {contrib.currency}) from {contrib.contributor.email} settled into available balance.',
                )
                return redirect(f"{reverse('core:contributions')}?group={active_group.id}")
            except (PermissionDenied, ValidationError) as exc:
                if isinstance(exc, PermissionDenied):
                    raise
                messages.error(request, str(exc))

        elif action == 'toggle_contribution_approval':
            required = request.POST.get('require_contribution_approval') == 'true'
            limit = set_contribution_approval_required(
                group=active_group,
                actor=request.user,
                required=required,
            )
            state_label = 'ENABLED' if limit.require_contribution_approval else 'DISABLED'
            messages.info(
                request,
                f'Contribution Admin Approval is now {state_label} for {active_group.name}.',
            )
            return redirect(f"{reverse('core:contributions')}?group={active_group.id}")

    pending_contributions = []
    pending_ach_contributions = []
    contribution_history = []
    require_approval = False
    wallet_summary = None
    status_filter = (request.GET.get('status') or 'all').strip()

    if active_group:
        wallet_summary = get_group_wallet_summary(group=active_group, user=request.user)
        limit, _ = SpendingLimit.objects.get_or_create(group=active_group)
        require_approval = limit.require_contribution_approval

        pending_contributions = (
            ContributionRequest.objects.filter(
                group=active_group,
                status=ContributionRequest.Status.PENDING_APPROVAL,
            )
            .select_related('contributor')
            .order_by('-created_at')
        )
        pending_ach_contributions = (
            ContributionRequest.objects.filter(
                group=active_group,
                status=ContributionRequest.Status.PENDING,
            )
            .select_related('contributor')
            .order_by('-created_at')
        )
        history_qs = (
            ContributionRequest.objects.filter(group=active_group)
            .select_related('contributor', 'reviewed_by', 'transaction')
            .order_by('-created_at')
        )
        if status_filter and status_filter != 'all':
            history_qs = history_qs.filter(status=status_filter)
        contribution_history = history_qs[:50]

    can_manage_group = bool(
        my_membership and my_membership.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    )
    can_contribute = bool(
        my_membership
        and my_membership.role
        in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN, GroupMembership.Role.MEMBER}
    )

    return render(
        request,
        'core/contributions.html',
        {
            'active_page': 'contributions',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'wallet_summary': wallet_summary,
            'deposit_form': deposit_form,
            'require_approval': require_approval,
            'pending_contributions': pending_contributions,
            'pending_ach_contributions': pending_ach_contributions,
            'contribution_history': contribution_history,
            'status_filter': status_filter,
            'can_manage_group': can_manage_group,
            'can_contribute': can_contribute,
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def payment_view(request):
    """Submit outbound PaymentRequests and handle Group Admin approvals/rejections."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    payment_form = PaymentRequestForm(
        initial={
            'group_id': active_group.id if active_group else '',
            'payment_date': timezone.localdate().isoformat(),
            'idempotency_key': str(uuid.uuid4()),
        }
    )

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'submit_payment':
            payment_form = PaymentRequestForm(data=request.POST)
            if payment_form.is_valid():
                cd = payment_form.cleaned_data
                target_membership = memberships.filter(group_id=cd['group_id']).first()
                if not target_membership:
                    raise PermissionDenied('You do not belong to the selected group.')
                if target_membership.role not in {
                    GroupMembership.Role.OWNER,
                    GroupMembership.Role.ADMIN,
                    GroupMembership.Role.MEMBER,
                }:
                    raise PermissionDenied('Read-only Viewers cannot initiate payments.')
                try:
                    pay_req = submit_payment_request(
                        group=target_membership.group,
                        user=request.user,
                        amount=cd['amount'],
                        recipient_name=cd['recipient_name'],
                        payment_reason=cd['payment_reason'],
                        reason=cd['reason'],
                        payment_date=cd['payment_date'],
                        idempotency_key=cd['idempotency_key'],
                        request_type=cd['request_type'],
                        receipt_reference=cd.get('receipt_reference', ''),
                    )
                    messages.success(
                        request,
                        f'Demo payment for {pay_req.recipient_name} ({pay_req.get_payment_reason_display()} - {pay_req.amount:.2f} {pay_req.currency}) recorded: {pay_req.get_status_display()}.',
                    )
                    return redirect(f"{reverse('core:payments')}?group={target_membership.group_id}")
                except PermissionDenied:
                    raise
                except (InsufficientFundsError, DuplicateTransactionError, ValidationError) as exc:
                    messages.error(request, str(exc))
            else:
                messages.error(request, 'Please complete all required payment fields including payment reason and date.')
        elif action in ('approve_payment', 'reject_payment'):
            pay_req = _get_object_or_404_uuid(PaymentRequest, request.POST.get('payment_request_id'))
            try:
                if action == 'approve_payment':
                    approve_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.success(request, f'Payment to {pay_req.recipient_name} approved and settled.')
                else:
                    reject_payment_request(payment_request=pay_req, reviewer=request.user)
                    messages.warning(request, f'Payment to {pay_req.recipient_name} rejected; reserved funds released.')
            except (PermissionDenied, InsufficientFundsError, ValidationError) as exc:
                messages.error(request, str(exc))
            return redirect('core:payments')

    group_ids = [m.group_id for m in memberships]
    admin_group_ids = {
        m.group_id
        for m in memberships
        if m.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    }
    payment_requests = (
        PaymentRequest.objects.filter(group_id__in=group_ids)
        .select_related('group', 'requested_by', 'reviewed_by')
        .order_by('-created_at')[:25]
    )

    return render(
        request,
        'core/payment.html',
        {
            'active_page': 'payments',
            'memberships': memberships,
            'active_group': active_group,
            'payment_form': payment_form,
            'payment_requests': payment_requests,
            'admin_group_ids': admin_group_ids,
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def recurring_payments_view(request):
    """Configure, pause/resume/cancel, and monitor automated demo recurring payments."""
    from .tasks import process_due_recurring_payments_task

    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    today = timezone.localdate()
    recurring_form = RecurringPaymentForm(
        initial={
            'group_id': active_group.id if active_group else '',
            'start_date': today.isoformat(),
            'next_run_date': today.isoformat(),
            'frequency': RecurringPayment.Frequency.MONTHLY,
            'payment_reason': PaymentRequest.PaymentReason.HOUSE_RENT,
        }
    )

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create_recurring':
            recurring_form = RecurringPaymentForm(data=request.POST)
            if recurring_form.is_valid():
                cd = recurring_form.cleaned_data
                target_membership = memberships.filter(group_id=cd['group_id']).first()
                if not target_membership:
                    raise PermissionDenied('You do not belong to the selected group.')
                if target_membership.role not in {
                    GroupMembership.Role.OWNER,
                    GroupMembership.Role.ADMIN,
                    GroupMembership.Role.MEMBER,
                }:
                    raise PermissionDenied('Read-only Viewers cannot configure recurring payments.')
                try:
                    rp = create_recurring_payment(
                        group=target_membership.group,
                        user=request.user,
                        title=cd['title'],
                        recipient_or_rail=cd['recipient_or_rail'],
                        amount=cd['amount'],
                        frequency=cd['frequency'],
                        custom_interval_days=cd.get('custom_interval_days'),
                        start_date=cd['start_date'],
                        end_date=cd.get('end_date'),
                        next_run_date=cd['next_run_date'],
                        payment_reason=cd['payment_reason'],
                        description=cd.get('description', ''),
                    )
                    # Trigger upcoming notification immediately if due within 3 days
                    send_upcoming_recurring_payment_notifications(
                        days_ahead=3, group=target_membership.group
                    )
                    messages.success(
                        request,
                        f'Demo recurring payment "{rp.title}" ({rp.get_frequency_display()}) scheduled cleanly.',
                    )
                    return redirect(f"{reverse('core:recurring-payments')}?group={target_membership.group_id}")
                except PermissionDenied:
                    raise
                except ValidationError as exc:
                    messages.error(request, str(exc))
            else:
                messages.error(request, 'Please correct the recurring payment schedule fields below.')
        elif action in ('pause_recurring', 'resume_recurring', 'cancel_recurring'):
            rp = _get_object_or_404_uuid(RecurringPayment, request.POST.get('recurring_id'))
            status_action = action.replace('_recurring', '')
            try:
                updated = update_recurring_payment_status(
                    recurring_payment=rp,
                    actor=request.user,
                    action=status_action,
                )
                messages.success(
                    request,
                    f'Recurring schedule "{updated.title}" updated to {updated.get_status_display()}.',
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                messages.error(request, str(exc))
            return redirect(f"{reverse('core:recurring-payments')}?group={rp.group_id}")
        elif action == 'run_due_schedules':
            target_gid = request.POST.get('group_id') or (active_group.id if active_group else None)
            target_membership = memberships.filter(group_id=target_gid).first()
            if not target_membership or target_membership.role not in {
                GroupMembership.Role.OWNER,
                GroupMembership.Role.ADMIN,
            }:
                raise PermissionDenied('Only Group Owners or Admins can manually run due schedules.')
            # Scope manual run strictly to the authorized target group.
            async_res = process_due_recurring_payments_task.delay(
                group_id=str(target_membership.group_id),
            )
            summary = async_res.result if hasattr(async_res, 'result') and async_res.result else None
            if summary:
                messages.info(
                    request,
                    f"Scheduler run complete: {summary['succeeded']} succeeded, {summary['failed']} failed, {summary['upcoming_notified']} upcoming notified.",
                )
            else:
                messages.info(request, 'Due recurring payment task dispatched to background worker.')
            return redirect(f"{reverse('core:recurring-payments')}?group={target_membership.group_id}")
        elif action == 'mark_notifications_read':
            Notification.objects.filter(
                recipient=request.user,
                notification_type__in=[
                    Notification.NotificationType.RECURRING_UPCOMING,
                    Notification.NotificationType.RECURRING_SUCCESS,
                    Notification.NotificationType.RECURRING_FAILED,
                ],
                is_read=False,
            ).update(is_read=True, read_at=timezone.now())
            messages.success(request, 'Recurring payment alerts marked as read.')
            return redirect('core:recurring-payments')

    group_ids = [m.group_id for m in memberships]
    admin_group_ids = {
        m.group_id
        for m in memberships
        if m.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    }
    schedules = (
        RecurringPayment.objects.filter(group_id__in=group_ids)
        .select_related('group', 'created_by')
        .order_by('next_run_date', '-created_at')
    )
    executions = (
        RecurringPaymentExecution.objects.filter(recurring_payment__group_id__in=group_ids)
        .select_related('recurring_payment', 'recurring_payment__group', 'transaction')
        .order_by('-executed_at')[:30]
    )
    recurring_notifications = (
        Notification.objects.filter(
            recipient=request.user,
            notification_type__in=[
                Notification.NotificationType.RECURRING_UPCOMING,
                Notification.NotificationType.RECURRING_SUCCESS,
                Notification.NotificationType.RECURRING_FAILED,
            ],
        )
        .select_related('group')
        .order_by('-created_at')[:20]
    )
    unread_recurring_count = sum(1 for n in recurring_notifications if not n.is_read)

    return render(
        request,
        'core/recurring_payments.html',
        {
            'active_page': 'recurring',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'recurring_form': recurring_form,
            'schedules': schedules,
            'executions': executions,
            'recurring_notifications': recurring_notifications,
            'unread_recurring_count': unread_recurring_count,
            'admin_group_ids': admin_group_ids,
        },
    )


@verified_login_required
def notifications_view(request):
    """
    In-app Notification Center showing invitations, contribution requests,
    admin approvals, payment successes/failures, recurring reminders, spending limit
    warnings, and group announcements, with mark-as-read & group broadcast actions.
    """
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    admin_memberships = [
        m
        for m in memberships
        if m.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    ]
    announcement_form = GroupAnnouncementForm(
        initial={'group_id': admin_memberships[0].group_id if admin_memberships else ''}
    )

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'mark_one_read':
            notif = _get_object_or_404_uuid(
                Notification, request.POST.get('notification_id'), recipient=request.user
            )
            if not notif.is_read:
                notif.is_read = True
                notif.read_at = timezone.now()
                notif.save(update_fields=['is_read', 'read_at'])
            messages.success(request, 'Notification marked as read.')
            return redirect(request.get_full_path())
        elif action == 'mark_all_read':
            count = mark_notifications_read_for_user(user=request.user)
            messages.success(request, f'Marked {count} notification(s) as read.')
            return redirect('core:notifications')
        elif action == 'post_announcement':
            announcement_form = GroupAnnouncementForm(data=request.POST)
            if announcement_form.is_valid():
                cd = announcement_form.cleaned_data
                target_membership = memberships.filter(group_id=cd['group_id']).first()
                if not target_membership:
                    raise PermissionDenied('You do not belong to the selected group.')
                try:
                    created = create_group_announcement(
                        group=target_membership.group,
                        actor=request.user,
                        title=cd['title'],
                        message=cd['message'],
                    )
                    messages.success(
                        request,
                        f'Announcement sent to {len(created)} active member(s) of {target_membership.group.name}.',
                    )
                    return redirect('core:notifications')
                except PermissionDenied:
                    raise
                except ValidationError as exc:
                    messages.error(request, str(exc))
            else:
                messages.error(request, 'Please enter both an announcement title and message.')

    category = (request.GET.get('category') or 'all').strip()
    qs = Notification.objects.filter(recipient=request.user).select_related('group')
    if category == 'unread':
        qs = qs.filter(is_read=False)
    elif category == 'RECURRING':
        qs = qs.filter(
            notification_type__in=[
                Notification.NotificationType.RECURRING_UPCOMING,
                Notification.NotificationType.RECURRING_SUCCESS,
                Notification.NotificationType.RECURRING_FAILED,
            ]
        )
    elif category in Notification.NotificationType.values:
        qs = qs.filter(notification_type=category)

    notifications_list = qs.order_by('-created_at')[:100]
    unread_total = Notification.objects.filter(recipient=request.user, is_read=False).count()

    return render(
        request,
        'core/notifications.html',
        {
            'active_page': 'notifications',
            'memberships': memberships,
            'admin_memberships': admin_memberships,
            'active_group': active_group,
            'announcement_form': announcement_form,
            'notifications_list': notifications_list,
            'unread_total': unread_total,
            'selected_category': category,
        },
    )


def _filtered_user_transactions(request):
    memberships = _get_user_memberships(request.user)
    group_ids = [m.group_id for m in memberships]
    qs = (
        Transaction.objects.filter(group_id__in=group_ids)
        .select_related('group', 'initiated_by', 'initiated_by__profile', 'approved_by', 'reversed_transaction')
        .order_by('-created_at')
    )

    q = (request.GET.get('q') or '').strip()
    tx_type = (request.GET.get('type') or '').strip()
    tx_status = (request.GET.get('status') or '').strip()
    group_filter = (request.GET.get('group') or '').strip()
    member_filter = (request.GET.get('member') or '').strip()
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()

    if group_filter:
        parsed_gf = _parse_uuid(group_filter)
        if not parsed_gf or not memberships.filter(group_id=parsed_gf).exists():
            raise PermissionDenied('You do not have access to this group ledger.')
        qs = qs.filter(group_id=parsed_gf)
    if member_filter:
        parsed_mf = _parse_uuid(member_filter)
        if parsed_mf:
            qs = qs.filter(initiated_by_id=parsed_mf)
        else:
            qs = qs.none()
    if tx_type and tx_type != 'all':
        qs = qs.filter(transaction_type=tx_type)
    if tx_status and tx_status != 'all':
        qs = qs.filter(status=tx_status)
    if date_from:
        try:
            qs = qs.filter(created_at__date__gte=date.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            qs = qs.filter(created_at__date__lte=date.fromisoformat(date_to))
        except ValueError:
            pass
    if q:
        qs = qs.filter(
            Q(reference_code__icontains=q)
            | Q(description__icontains=q)
            | Q(counterparty_name__icontains=q)
            | Q(reason_label__icontains=q)
            | Q(group__name__icontains=q)
            | Q(initiated_by__email__icontains=q)
        )
    return memberships, qs


@verified_login_required
@rate_limit_post('ledger_reverse', limit=20, window_seconds=60)
def transaction_history(request):
    """Display paginated, group-isolated immutable ledger Transaction history and handle reversals."""
    memberships, qs = _filtered_user_transactions(request)

    if request.method == 'POST' and request.POST.get('action') == 'reverse_transaction':
        orig_tx = _get_object_or_404_uuid(Transaction, request.POST.get('transaction_id'))
        reversal_reason = (request.POST.get('reversal_reason') or '').strip()
        idem_key = request.POST.get('idempotency_key') or str(uuid.uuid4())
        try:
            rev = reverse_settled_transaction(
                original_tx=orig_tx,
                actor=request.user,
                reversal_reason=reversal_reason,
                idempotency_key=idem_key,
            )
            messages.success(
                request,
                f'Reversal entry {rev.reference_code} posted for {orig_tx.reference_code}.',
            )
            return redirect('core:transactions')
        except PermissionDenied:
            raise
        except (DuplicateTransactionError, InsufficientFundsError, ValidationError) as exc:
            messages.error(request, str(exc))

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    admin_group_ids = {
        m.group_id
        for m in memberships
        if m.role in {GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN}
    }

    group_ids = [m.group_id for m in memberships]
    member_choices = (
        User.objects.filter(
            group_memberships__group_id__in=group_ids,
            group_memberships__status=GroupMembership.Status.ACTIVE,
        )
        .select_related('profile')
        .distinct()
        .order_by('email')
    )

    tx_rows = []
    for tx in page_obj.object_list.select_related('reversal_entry'):
        paid_by = (
            tx.initiated_by.profile.full_name
            if hasattr(tx.initiated_by, 'profile') and tx.initiated_by.profile.full_name
            else (tx.initiated_by.get_full_name() or tx.initiated_by.email)
        )
        paid_to = tx.counterparty_name or f'{tx.group.name} (Shared Wallet)'
        reason_text = tx.reason_label or tx.get_transaction_type_display()
        has_reversal = getattr(tx, 'reversal_entry', None) is not None
        can_reverse = (
            tx.group_id in admin_group_ids
            and tx.status == Transaction.Status.SETTLED
            and tx.transaction_type
            not in {
                Transaction.TransactionType.REVERSAL,
                Transaction.TransactionType.TRANSFER_OUT,
                Transaction.TransactionType.TRANSFER_IN,
            }
            and tx.direction in {Transaction.Direction.CREDIT, Transaction.Direction.DEBIT}
            and not has_reversal
        )
        tx_payload = json.dumps(
            {
                'tx_uuid': str(tx.id),
                'id': tx.reference_code,
                'time': tx.created_at.strftime('%Y-%m-%d %H:%M:%S UTC'),
                'group': tx.group.name,
                'paid_by': f'{paid_by} ({tx.initiated_by.email})',
                'paid_to': paid_to,
                'reason': reason_text,
                'desc': tx.description,
                'approver': tx.approved_by.email if tx.approved_by else 'Auto / N/A',
                'before': f'{tx.balance_before:.2f} {tx.currency}',
                'after': f'{tx.balance_after:.2f} {tx.currency}',
                'idempotency': tx.idempotency_key,
                'status': tx.get_status_display(),
                'receipt_url': reverse('core:transaction-receipt-pdf', kwargs={'tx_id': tx.id}),
            }
        )
        tx_rows.append(
            {
                'tx': tx,
                'paid_by': paid_by,
                'paid_to': paid_to,
                'reason_text': reason_text,
                'has_reversal': has_reversal,
                'can_reverse': can_reverse,
                'payload': tx_payload,
            }
        )

    return render(
        request,
        'core/transactions.html',
        {
            'active_page': 'transactions',
            'memberships': memberships,
            'member_choices': member_choices,
            'page_obj': page_obj,
            'tx_rows': tx_rows,
            'filters': {
                'q': request.GET.get('q', ''),
                'type': request.GET.get('type', 'all'),
                'status': request.GET.get('status', 'all'),
                'group': request.GET.get('group', ''),
                'member': request.GET.get('member', ''),
                'date_from': request.GET.get('date_from', ''),
                'date_to': request.GET.get('date_to', ''),
            },
        },
    )


@verified_login_required
def export_transactions_csv(request):
    """Export the user's filtered group transactions as CSV."""
    _, qs = _filtered_user_transactions(request)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="sharepay-ledger.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            'Transaction ID',
            'Group',
            'Paid By',
            'Paid To',
            'Amount',
            'Currency',
            'Reason',
            'Description',
            'Type',
            'Direction',
            'Date and Time (UTC)',
            'Status',
            'Balance Before',
            'Balance After',
        ]
    )
    for tx in qs[:1000]:
        paid_to = tx.counterparty_name or f'{tx.group.name} (Shared Wallet)'
        reason_text = tx.reason_label or tx.get_transaction_type_display()
        writer.writerow(
            [
                _csv_safe_cell(tx.reference_code),
                _csv_safe_cell(tx.group.name),
                _csv_safe_cell(tx.initiated_by.email),
                _csv_safe_cell(paid_to),
                f'{tx.amount:.4f}',
                tx.currency,
                _csv_safe_cell(reason_text),
                _csv_safe_cell(tx.description),
                tx.transaction_type,
                tx.direction,
                tx.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                _csv_safe_cell(tx.get_status_display()),
                f'{tx.balance_before:.4f}',
                f'{tx.balance_after:.4f}',
            ]
        )
    return response


@verified_login_required
def export_transactions_pdf(request):
    """Export the user's filtered group transactions as a formatted PDF statement."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    _, qs = _filtered_user_transactions(request)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    elements = [
        Paragraph('SharePay — Group Transaction History Statement', styles['Title']),
        Paragraph(
            f'Generated for {request.user.email} on {timezone.now().strftime("%Y-%m-%d %H:%M UTC")}',
            styles['Normal'],
        ),
        Spacer(1, 12),
    ]

    rows = [
        [
            'Transaction ID',
            'Paid By',
            'Paid To',
            'Amount',
            'Reason',
            'Date & Time (UTC)',
            'Status',
        ]
    ]
    for tx in qs[:250]:
        sign = '+' if tx.direction == Transaction.Direction.CREDIT else ('-' if tx.direction == Transaction.Direction.DEBIT else '')
        paid_to = tx.counterparty_name or f'{tx.group.name} (Shared Wallet)'
        reason_text = tx.reason_label or tx.get_transaction_type_display()
        rows.append(
            [
                tx.reference_code,
                tx.initiated_by.email,
                paid_to[:28],
                f'{sign}{tx.amount:.2f} {tx.currency}',
                reason_text[:24],
                tx.created_at.strftime('%Y-%m-%d %H:%M'),
                tx.get_status_display(),
            ]
        )

    table = Table(rows, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0B1F3A')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)

    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="sharepay-ledger.pdf"'
    return response


@verified_login_required
def export_transaction_receipt_pdf(request, tx_id):
    """Generate an individual SharePay PDF ledger receipt for an authorized group member."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    tx = get_object_or_404(
        Transaction.objects.select_related('group', 'initiated_by', 'initiated_by__profile', 'approved_by'),
        pk=tx_id,
    )
    if not GroupMembership.objects.filter(
        group=tx.group,
        user=request.user,
        status=GroupMembership.Status.ACTIVE,
    ).exists():
        raise PermissionDenied('You do not have permission to download this transaction receipt.')

    paid_by = (
        tx.initiated_by.profile.full_name
        if hasattr(tx.initiated_by, 'profile') and tx.initiated_by.profile.full_name
        else tx.initiated_by.email
    )
    paid_to = tx.counterparty_name or f'{tx.group.name} (Shared Wallet)'
    reason_text = tx.reason_label or tx.get_transaction_type_display()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    elements = [
        Paragraph('SharePay — Official Demo Transaction Receipt', styles['Title']),
        Paragraph('Share Money. Manage Together.', styles['Normal']),
        Spacer(1, 14),
    ]

    rows = [
        ['Field', 'Verified Ledger Value'],
        ['Receipt / Reference ID', tx.reference_code],
        ['Shared Account Group', tx.group.name],
        ['Transaction Type', tx.get_transaction_type_display()],
        ['Status', tx.get_status_display()],
        ['Amount', f'{tx.amount:.2f} {tx.currency} ({tx.get_direction_display()})'],
        ['Paid By', f'{paid_by} ({tx.initiated_by.email})'],
        ['Paid To / Counterparty', paid_to],
        ['Reason Category', reason_text],
        ['Description', tx.description],
        ['Balance Before', f'{tx.balance_before:.2f} {tx.currency}'],
        ['Balance After', f'{tx.balance_after:.2f} {tx.currency}'],
        ['Approved By', tx.approved_by.email if tx.approved_by else 'Auto / N/A'],
        ['Created At (UTC)', tx.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')],
        ['Settled At (UTC)', tx.settled_at.strftime('%Y-%m-%d %H:%M:%S UTC') if tx.settled_at else 'Pending'],
        ['Idempotency Key', tx.idempotency_key],
    ]

    table = Table(rows, colWidths=[160, 355])
    table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0B1F3A')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTNAME', (0, 1), (0, -1), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, -1), 9),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(table)
    elements.append(Spacer(1, 16))
    elements.append(
        Paragraph(
            'Simulated Demo Ledger Notice: This SharePay receipt reflects simulated demo funds only and is an immutable ledger record.',
            styles['Italic'],
        )
    )
    doc.build(elements)

    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="sharepay-receipt-{tx.reference_code}.pdf"'
    return response


def _resolve_analytics_group(request, memberships):
    group_id = (request.GET.get('group') or '').strip()
    if group_id:
        m = memberships.filter(group_id=group_id).first()
        if not m:
            raise PermissionDenied('You do not belong to the requested group.')
        return m.group
    active_group, _ = _resolve_active_group(request, memberships)
    return active_group


@verified_login_required
def analytics_dashboard_view(request):
    """Financial analytics dashboard with charts, member breakdowns, and monthly reports."""
    memberships = _get_user_memberships(request.user)
    active_group = _resolve_analytics_group(request, memberships)
    report_month = (request.GET.get('month') or '').strip() or None

    analytics = None
    chart_payload = None
    if active_group:
        analytics = get_group_analytics_report(
            group=active_group,
            user=request.user,
            report_month=report_month,
            require_admin=False,
        )
        chart_payload = {
            'currency': analytics['currency'],
            'monthly_labels': [m['label'] for m in analytics['monthly_series']],
            'monthly_contributions': [float(m['contributions']) for m in analytics['monthly_series']],
            'monthly_expenses': [float(m['expenses']) for m in analytics['monthly_series']],
            'category_labels': [c['category'] for c in analytics['expense_categories']],
            'category_totals': [float(c['total']) for c in analytics['expense_categories']],
            'member_labels': [m['name'] for m in analytics['member_breakdown']],
            'member_contributions': [float(m['contributions']) for m in analytics['member_breakdown']],
            'member_expenses': [float(m['expenses']) for m in analytics['member_breakdown']],
        }

    return render(
        request,
        'core/analytics.html',
        {
            'active_page': 'analytics',
            'memberships': memberships,
            'active_group': active_group,
            'analytics': analytics,
            'chart_payload': chart_payload,
        },
    )


@verified_login_required
def export_monthly_report_csv(request):
    """Allow Group Admins (OWNER/ADMIN) to download the monthly financial report as CSV."""
    memberships = _get_user_memberships(request.user)
    active_group = _resolve_analytics_group(request, memberships)
    if not active_group:
        raise PermissionDenied('No active group selected.')

    report_month = (request.GET.get('month') or '').strip() or None
    report = get_group_analytics_report(
        group=active_group,
        user=request.user,
        report_month=report_month,
        require_admin=True,
    )

    filename = f"sharepay-monthly-report-{active_group.slug}-{report['report_month']}.csv"
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)

    writer.writerow(['SharePay Monthly Financial Report (Demo Funds)'])
    writer.writerow(['Group', _csv_safe_cell(active_group.name)])
    writer.writerow(['Report Month', _csv_safe_cell(report['report_month_label'])])
    writer.writerow(['Currency', report['currency']])
    writer.writerow(['Total Group Contributions (All-Time)', f"{report['total_contributions']:.2f}"])
    writer.writerow(['Total Group Expenses (All-Time)', f"{report['total_expenses']:.2f}"])
    writer.writerow(['Remaining Available Balance', f"{report['remaining_balance']:.2f}"])
    writer.writerow(['Month Contributions', f"{report['selected_month_contributions']:.2f}"])
    writer.writerow(['Month Expenses', f"{report['selected_month_expenses']:.2f}"])
    writer.writerow([])

    writer.writerow(['Member-Wise Breakdown'])
    writer.writerow(['Member', 'Role', 'Total Contributions', 'Total Expenses', 'Month Contributions', 'Month Expenses'])
    for row in report['member_breakdown']:
        writer.writerow(
            [
                _csv_safe_cell(row['email']),
                _csv_safe_cell(row['role']),
                f"{row['contributions']:.2f}",
                f"{row['expenses']:.2f}",
                f"{row['month_contributions']:.2f}",
                f"{row['month_expenses']:.2f}",
            ]
        )
    writer.writerow([])

    writer.writerow(['Expense Categories'])
    writer.writerow(['Category', 'Total Amount', 'Transactions', 'Share (%)'])
    for cat in report['expense_categories']:
        writer.writerow([_csv_safe_cell(cat['category']), f"{cat['total']:.2f}", cat['count'], f"{cat['percentage']:.1f}%"])
    writer.writerow([])

    writer.writerow([_csv_safe_cell(f"Transactions for {report['report_month_label']}")])
    writer.writerow(['Reference ID', 'Initiated By', 'Paid To / Counterparty', 'Type', 'Reason', 'Amount', 'Date (UTC)', 'Status'])
    for tx in report['selected_month_transactions']:
        writer.writerow(
            [
                _csv_safe_cell(tx.reference_code),
                _csv_safe_cell(tx.initiated_by.email),
                _csv_safe_cell(tx.counterparty_name or active_group.name),
                tx.transaction_type,
                _csv_safe_cell(tx.reason_label or tx.get_transaction_type_display()),
                f"{tx.amount:.2f}",
                tx.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                _csv_safe_cell(tx.get_status_display()),
            ]
        )

    return response


@verified_login_required
def export_monthly_report_pdf(request):
    """Allow Group Admins (OWNER/ADMIN) to download a formatted PDF monthly financial report."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    memberships = _get_user_memberships(request.user)
    active_group = _resolve_analytics_group(request, memberships)
    if not active_group:
        raise PermissionDenied('No active group selected.')

    report_month = (request.GET.get('month') or '').strip() or None
    report = get_group_analytics_report(
        group=active_group,
        user=request.user,
        report_month=report_month,
        require_admin=True,
    )

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=28,
        rightMargin=28,
        topMargin=28,
        bottomMargin=28,
    )
    styles = getSampleStyleSheet()
    cur = report['currency']

    elements = [
        Paragraph(f"SharePay — Monthly Financial Report ({report['report_month_label']})", styles['Title']),
        Paragraph(
            f"Group: {active_group.name} | Prepared by {request.user.email} on {timezone.now().strftime('%Y-%m-%d %H:%M UTC')} (Demo Ledger)",
            styles['Normal'],
        ),
        Spacer(1, 12),
    ]

    def _styled_table(rows):
        tbl = Table(rows, repeatRows=1)
        tbl.setStyle(
            TableStyle(
                [
                    ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0B1F3A')),
                    ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                    ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                    ('FONTSIZE', (0, 0), (-1, -1), 8),
                    ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
                    ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                    ('TOPPADDING', (0, 0), (-1, -1), 5),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                ]
            )
        )
        return tbl

    elements.append(Paragraph('Wallet Summary', styles['Heading2']))
    elements.append(
        _styled_table(
            [
                ['Metric', 'Amount'],
                ['Total Group Contributions (All-Time)', f"{report['total_contributions']:.2f} {cur}"],
                ['Total Group Expenses (All-Time)', f"{report['total_expenses']:.2f} {cur}"],
                ['Remaining Available Balance', f"{report['remaining_balance']:.2f} {cur}"],
                [f"Contributions ({report['report_month_label']})", f"{report['selected_month_contributions']:.2f} {cur}"],
                [f"Expenses ({report['report_month_label']})", f"{report['selected_month_expenses']:.2f} {cur}"],
            ]
        )
    )
    elements.append(Spacer(1, 12))

    elements.append(Paragraph('Member-Wise Contributions & Expenses', styles['Heading2']))
    member_rows = [['Member', 'Role', 'Total Contrib', 'Total Expense', 'Month Contrib', 'Month Expense']]
    for row in report['member_breakdown']:
        member_rows.append(
            [
                row['email'][:30],
                row['role'],
                f"{row['contributions']:.2f} {cur}",
                f"{row['expenses']:.2f} {cur}",
                f"{row['month_contributions']:.2f} {cur}",
                f"{row['month_expenses']:.2f} {cur}",
            ]
        )
    elements.append(_styled_table(member_rows))
    elements.append(Spacer(1, 12))

    elements.append(Paragraph('Expense Categories', styles['Heading2']))
    cat_rows = [['Category', 'Total Spent', 'Count', 'Share']]
    if report['expense_categories']:
        for cat in report['expense_categories']:
            cat_rows.append(
                [cat['category'], f"{cat['total']:.2f} {cur}", str(cat['count']), f"{cat['percentage']:.1f}%"]
            )
    else:
        cat_rows.append(['No settled expenses recorded yet', '-', '0', '0.0%'])
    elements.append(_styled_table(cat_rows))
    elements.append(Spacer(1, 12))

    elements.append(Paragraph(f"Month Transactions ({report['report_month_label']})", styles['Heading2']))
    tx_rows = [['Ref ID', 'Member', 'Counterparty', 'Reason', 'Amount', 'Date (UTC)']]
    if report['selected_month_transactions']:
        for tx in report['selected_month_transactions'][:150]:
            tx_rows.append(
                [
                    tx.reference_code,
                    tx.initiated_by.email[:22],
                    (tx.counterparty_name or active_group.name)[:22],
                    (tx.reason_label or tx.get_transaction_type_display())[:18],
                    f"{tx.amount:.2f} {cur}",
                    tx.created_at.strftime('%Y-%m-%d %H:%M'),
                ]
            )
    else:
        tx_rows.append(['No transactions recorded in this month', '-', '-', '-', '-', '-'])
    elements.append(_styled_table(tx_rows))

    doc.build(elements)
    buf.seek(0)
    filename = f"sharepay-monthly-report-{active_group.slug}-{report['report_month']}.pdf"
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@platform_admin_required
def admin_dashboard(request):
    """Render and manage platform-wide wallets, approvals, users, and audit logs."""
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'toggle_wallet_freeze':
            wallet = _get_object_or_404_uuid(GroupWallet, request.POST.get('wallet_id'))
            updated = toggle_wallet_freeze(
                wallet=wallet,
                admin_user=request.user,
                reason=request.POST.get('reason', 'Admin compliance toggle'),
            )
            messages.info(request, f'{updated.group.name} wallet is now {updated.status}.')
            return redirect('core:admin-dashboard')
        elif action in ('approve_group', 'reject_group'):
            grp = _get_object_or_404_uuid(Group, request.POST.get('group_id'))
            grp.status = Group.Status.ACTIVE if action == 'approve_group' else Group.Status.REJECTED
            grp.approved_by = request.user
            grp.approved_at = timezone.now()
            grp.save(update_fields=['status', 'approved_by', 'approved_at', 'updated_at'])
            AuditLog.objects.create(
                actor=request.user,
                group=grp,
                action=f'ADMIN_{action.upper()}',
                target_model='Group',
                target_id=str(grp.id),
                ip_address=_get_client_ip(request),
            )
            messages.success(request, f'Group {grp.name} marked {grp.status}.')
            return redirect('core:admin-dashboard')

    total_tvl = GroupWallet.objects.aggregate(total=Sum('available_balance'))['total'] or Decimal('0.00')
    pending_groups = Group.objects.filter(status=Group.Status.PENDING_APPROVAL).select_related('owner')
    frozen_wallets_count = GroupWallet.objects.filter(status=GroupWallet.Status.FROZEN).count()
    wallets = GroupWallet.objects.select_related('group').order_by('-updated_at')[:25]
    audit_logs = AuditLog.objects.select_related('actor', 'group').order_by('-created_at')[:40]
    managed_users = User.objects.select_related('profile').order_by('-created_at')[:25]

    return render(
        request,
        'core/admin_dashboard.html',
        {
            'active_page': 'admin',
            'total_tvl': total_tvl,
            'pending_groups': pending_groups,
            'pending_groups_count': pending_groups.count(),
            'frozen_wallets_count': frozen_wallets_count,
            'wallets': wallets,
            'audit_logs': audit_logs,
            'managed_users': managed_users,
        },
    )


def _render_profile_management(request, target_user, redirect_url):
    """Shared profile management handler enforcing self-only or admin-authorized edits."""
    profile, _ = UserProfile.objects.get_or_create(
        user=target_user,
        defaults={
            'full_name': f'{target_user.first_name} {target_user.last_name}'.strip()
            or target_user.email,
        },
    )
    is_self = target_user.pk == request.user.pk

    profile_form = ProfileUpdateForm(
        target_user=target_user,
        initial={
            'full_name': profile.full_name,
            'email': target_user.email,
            'phone_number': profile.phone_number,
        },
    )
    settings_form = AccountSettingsForm(
        initial={
            'default_currency': profile.default_currency,
            'timezone': profile.timezone,
            'mfa_enabled': target_user.mfa_enabled,
            'notify_deposits': profile.notify_deposits,
            'notify_approvals': profile.notify_approvals,
            'notify_security': profile.notify_security,
            'payout_bank_name': profile.payout_bank_name,
            'payout_account_last4': profile.payout_account_last4,
        }
    )
    password_form = PasswordUpdateForm(user=target_user) if is_self else None

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_profile':
            profile_form = ProfileUpdateForm(
                target_user=target_user,
                data=request.POST,
                files=request.FILES,
            )
            if profile_form.is_valid():
                old_email = target_user.email
                new_email = profile_form.cleaned_data['email']
                before_state = {
                    'full_name': profile.full_name,
                    'email': old_email,
                    'phone_number': profile.phone_number,
                }

                profile.full_name = profile_form.cleaned_data['full_name']
                profile.phone_number = profile_form.cleaned_data['phone_number']

                if profile_form.cleaned_data.get('remove_picture') and profile.profile_picture:
                    profile.profile_picture.delete(save=False)
                    profile.profile_picture = None
                elif profile_form.cleaned_data.get('profile_picture'):
                    if profile.profile_picture:
                        profile.profile_picture.delete(save=False)
                    profile.profile_picture = profile_form.cleaned_data['profile_picture']

                profile.save()

                email_changed = new_email != old_email
                if email_changed:
                    target_user.email = new_email
                    target_user.is_email_verified = True
                    target_user.save(update_fields=['email', 'is_email_verified', 'updated_at'])
                    send_mail(
                        'SharePay Email Address Updated',
                        f'Your SharePay account email was changed from {old_email} to {new_email}.',
                        settings.DEFAULT_FROM_EMAIL,
                        [old_email, new_email],
                        fail_silently=True,
                    )

                AuditLog.objects.create(
                    actor=request.user,
                    action='PROFILE_UPDATED',
                    target_model='UserProfile',
                    target_id=str(profile.id),
                    before_state=before_state,
                    after_state={
                        'full_name': profile.full_name,
                        'email': target_user.email,
                        'phone_number': profile.phone_number,
                    },
                    ip_address=_get_client_ip(request),
                )
                messages.success(request, 'Profile details updated successfully.')
                return redirect(redirect_url)

        elif action == 'update_settings':
            settings_form = AccountSettingsForm(data=request.POST)
            if settings_form.is_valid():
                cd = settings_form.cleaned_data
                profile.default_currency = cd['default_currency']
                profile.timezone = cd['timezone']
                profile.notify_deposits = cd['notify_deposits']
                profile.notify_approvals = cd['notify_approvals']
                profile.notify_security = cd['notify_security']
                profile.payout_bank_name = cd['payout_bank_name']
                profile.payout_account_last4 = cd['payout_account_last4']
                profile.save()

                target_user.mfa_enabled = cd['mfa_enabled']
                generated_secret = False
                if target_user.mfa_enabled and not target_user.mfa_secret:
                    target_user.mfa_secret = generate_mfa_secret()
                    generated_secret = True
                elif not target_user.mfa_enabled:
                    target_user.mfa_secret = ''
                target_user.save(update_fields=['mfa_enabled', 'mfa_secret', 'updated_at'])

                AuditLog.objects.create(
                    actor=request.user,
                    action='ACCOUNT_SETTINGS_UPDATED',
                    target_model='UserProfile',
                    target_id=str(profile.id),
                    after_state={
                        'default_currency': profile.default_currency,
                        'timezone': profile.timezone,
                        'mfa_enabled': target_user.mfa_enabled,
                    },
                    ip_address=_get_client_ip(request),
                )
                if generated_secret:
                    messages.info(
                        request,
                        'Account settings saved. Add your new 2FA setup key below in an authenticator app to use 6-digit login verification.',
                    )
                else:
                    messages.success(request, 'Account settings saved successfully.')
                return redirect(redirect_url)

        elif action == 'rotate_mfa_secret':
            if not is_self:
                raise PermissionDenied('Only the account owner can manage their authenticator secret.')
            target_user.mfa_enabled = True
            target_user.mfa_secret = generate_mfa_secret()
            target_user.save(update_fields=['mfa_enabled', 'mfa_secret', 'updated_at'])
            AuditLog.objects.create(
                actor=request.user,
                action='MFA_SECRET_ROTATED',
                target_model='User',
                target_id=str(target_user.id),
                ip_address=_get_client_ip(request),
            )
            messages.success(request, 'New 2FA authenticator secret generated. Re-enroll in your authenticator app and verify below.')
            return redirect(redirect_url)

        elif action == 'verify_mfa_setup':
            if not is_self:
                raise PermissionDenied('Only the account owner can verify their authenticator setup.')
            mfa_form = MfaCodeForm(data=request.POST)
            if mfa_form.is_valid() and target_user.mfa_secret and verify_totp_code(
                target_user.mfa_secret, mfa_form.cleaned_data['code'], user_id=target_user.pk
            ):
                target_user.mfa_enabled = True
                target_user.save(update_fields=['mfa_enabled', 'updated_at'])
                AuditLog.objects.create(
                    actor=request.user,
                    action='MFA_SETUP_VERIFIED',
                    target_model='User',
                    target_id=str(target_user.id),
                    ip_address=_get_client_ip(request),
                )
                messages.success(request, 'Authenticator code verified! 2FA challenge is active for future sign-ins.')
            else:
                messages.error(request, 'Invalid or expired 6-digit authenticator code. Please try the current code in your app.')
            return redirect(redirect_url)

        elif action == 'disable_mfa':
            if not is_self:
                raise PermissionDenied('Only the account owner can disable their 2FA.')
            target_user.mfa_enabled = False
            target_user.mfa_secret = ''
            target_user.save(update_fields=['mfa_enabled', 'mfa_secret', 'updated_at'])
            AuditLog.objects.create(
                actor=request.user,
                action='MFA_DISABLED',
                target_model='User',
                target_id=str(target_user.id),
                ip_address=_get_client_ip(request),
            )
            messages.warning(request, 'Two-Factor Authentication has been disabled for your account.')
            return redirect(redirect_url)

        elif action == 'revoke_other_sessions':
            if not is_self:
                raise PermissionDenied('Only the account owner can revoke their active sessions.')
            revoked_count = revoke_other_user_sessions(
                user=target_user,
                current_session_key=request.session.session_key,
                actor=request.user,
            )
            messages.success(
                request,
                f'Revoked {revoked_count} other active browser session(s). Your current session stays active.',
            )
            return redirect(redirect_url)

        elif action == 'update_password':
            if not is_self:
                raise PermissionDenied('Only the account owner can change their password here.')
            password_form = PasswordUpdateForm(user=target_user, data=request.POST)
            if password_form.is_valid():
                target_user.set_password(password_form.cleaned_data['new_password'])
                target_user.save(update_fields=['password', 'updated_at'])
                update_session_auth_hash(request, target_user)
                revoked_count = 0
                if request.POST.get('revoke_others') in ('on', 'true', '1'):
                    revoked_count = revoke_other_user_sessions(
                        user=target_user,
                        current_session_key=request.session.session_key,
                        actor=request.user,
                    )
                AuditLog.objects.create(
                    actor=request.user,
                    action='PASSWORD_CHANGED',
                    target_model='User',
                    target_id=str(target_user.id),
                    after_state={'revoked_other_sessions': revoked_count},
                    ip_address=_get_client_ip(request),
                )
                messages.success(request, 'Your password has been updated.')
                return redirect(redirect_url)
            messages.error(request, 'Password update failed. Please review the highlighted errors below.')

    mfa_uri = (
        get_totp_uri(target_user, target_user.mfa_secret)
        if is_self and target_user.mfa_enabled and target_user.mfa_secret
        else ''
    )
    mfa_qr_svg = build_totp_qr_svg(mfa_uri) if mfa_uri else ''

    return render(
        request,
        'core/profile.html',
        {
            'active_page': 'profile',
            'target_user': target_user,
            'profile': profile,
            'is_self': is_self,
            'profile_form': profile_form,
            'settings_form': settings_form,
            'password_form': password_form,
            'mfa_secret_display': target_user.mfa_secret if (is_self and target_user.mfa_enabled) else '',
            'mfa_uri': mfa_uri,
            'mfa_qr_svg': mfa_qr_svg,
        },
    )


@verified_login_required
def user_profile(request):
    """Allow an authenticated user to view and update only their own profile."""
    return _render_profile_management(request, request.user, reverse('core:profile'))


@verified_login_required
def manage_user_profile(request, user_id):
    """
    Allow users to access their own profile by ID, or authorized Platform Admins
    to view/edit another user's profile. Unauthorized cross-user access returns 403.
    """
    target_user = get_object_or_404(User, pk=user_id)
    if target_user.pk != request.user.pk:
        if not _is_authorized_admin(request.user):
            AuditLog.objects.create(
                actor=request.user,
                action='UNAUTHORIZED_PROFILE_ACCESS',
                target_model='User',
                target_id=str(target_user.id),
                ip_address=_get_client_ip(request),
            )
            raise PermissionDenied('You can only view or modify your own profile.')

        if (
            target_user.platform_role == User.PlatformRole.SUPER_ADMIN
            and request.user.platform_role != User.PlatformRole.SUPER_ADMIN
            and not request.user.is_superuser
        ):
            raise PermissionDenied('Insufficient privileges to modify a Super Admin profile.')

    return _render_profile_management(
        request,
        target_user,
        reverse('core:manage-profile', kwargs={'user_id': target_user.pk}),
    )


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def health_check(request):
    """Verify Django REST Framework and database connectivity without leaking internals."""
    db_status = 'connected'
    http_status = status.HTTP_200_OK
    t0 = time.perf_counter()

    try:
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT 1;')
    except OperationalError:
        db_status = 'unavailable'
        http_status = status.HTTP_503_SERVICE_UNAVAILABLE
    db_latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    return Response(
        {
            'status': 'ok' if db_status == 'connected' else 'degraded',
            'service': 'sharepay-platform',
            'framework': 'django-rest-framework',
            'database_status': db_status,
            'db_latency_ms': db_latency_ms,
            'demo_money_only': getattr(settings, 'DEMO_MONEY_ONLY', True),
            'real_money_payments_enabled': getattr(settings, 'REAL_MONEY_PAYMENTS_ENABLED', False),
        },
        status=http_status,
    )


@verified_login_required
@rate_limit_post('group_chat', limit=30, window_seconds=60)
def group_chat_view(request):
    """Render and handle member communication chat within an authorized shared group."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)

    if request.method == 'POST' and active_group:
        try:
            post_group_message(
                group=active_group,
                sender=request.user,
                body=request.POST.get('body', ''),
            )
            messages.success(request, 'Message sent to group chat.')
        except (PermissionDenied, ValidationError) as exc:
            messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
        return redirect(f"{reverse('core:group-chat')}?group={active_group.id}")

    chat_messages = (
        list_group_messages(group=active_group, viewer=request.user, limit=60)
        if active_group
        else []
    )
    return render(
        request,
        'core/group_chat.html',
        {
            'active_page': 'chat',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'chat_messages': chat_messages,
        },
    )


@verified_login_required
@rate_limit_post('financial_web', limit=40, window_seconds=60)
def transfers_view(request):
    """Execute simulated wallet-to-wallet internal transfers between active shared accounts."""
    memberships = _get_user_memberships(request.user)
    active_group, my_membership = _resolve_active_group(request, memberships)
    transfer_form = InternalTransferForm(
        initial={
            'source_group_id': active_group.id if active_group else '',
            'idempotency_key': str(uuid.uuid4()),
        }
    )

    if request.method == 'POST':
        transfer_form = InternalTransferForm(data=request.POST)
        if transfer_form.is_valid():
            cd = transfer_form.cleaned_data
            src_membership = memberships.filter(group_id=cd['source_group_id']).first()
            if not src_membership:
                raise PermissionDenied('You do not belong to the selected source shared account.')
            if src_membership.role not in {
                GroupMembership.Role.OWNER,
                GroupMembership.Role.ADMIN,
                GroupMembership.Role.MEMBER,
            }:
                raise PermissionDenied('Read-only Viewers cannot initiate internal transfers.')

            dest_group = None
            dest_code = (cd.get('destination_invite_code') or '').strip().upper()
            if dest_code:
                dest_group = Group.objects.filter(invitation_code__iexact=dest_code).first()
                if not dest_group:
                    messages.error(request, 'No active shared account matches that invitation code.')
            elif cd.get('destination_group_id'):
                dest_membership = memberships.filter(group_id=cd['destination_group_id']).first()
                if not dest_membership:
                    raise PermissionDenied('Select a valid destination shared account or enter an invitation code.')
                dest_group = dest_membership.group

            recipient_user = None
            rec_email = (cd.get('recipient_email') or '').strip().lower()
            if rec_email:
                recipient_user = User.objects.filter(email__iexact=rec_email, is_active=True).first()
                if not recipient_user:
                    messages.error(request, f'No active SharePay user found for {rec_email}.')
                    dest_group = None

            if dest_group:
                try:
                    out_tx, in_tx = execute_internal_transfer(
                        source_group=src_membership.group,
                        destination_group=dest_group,
                        actor=request.user,
                        amount=cd['amount'],
                        payment_reason=cd['payment_reason'],
                        description=cd['description'],
                        idempotency_key=cd['idempotency_key'],
                        recipient_user=recipient_user,
                    )
                    messages.success(
                        request,
                        f'Simulated internal transfer {out_tx.reference_code} ({out_tx.amount:.2f} {out_tx.currency}) sent from {src_membership.group.name} to {dest_group.name} ({in_tx.reference_code}).',
                    )
                    return redirect(f"{reverse('core:transfers')}?group={src_membership.group_id}")
                except PermissionDenied:
                    raise
                except (InsufficientFundsError, DuplicateTransactionError, ValidationError) as exc:
                    messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
        else:
            first_err = next(iter(transfer_form.errors.values()))[0] if transfer_form.errors else 'Please review the transfer form.'
            messages.error(request, first_err)

    group_ids = [m.group_id for m in memberships]
    recent_transfers = (
        Transaction.objects.filter(
            group_id__in=group_ids,
            transaction_type__in=[
                Transaction.TransactionType.TRANSFER_OUT,
                Transaction.TransactionType.TRANSFER_IN,
            ],
        )
        .select_related('group', 'initiated_by')
        .order_by('-created_at')[:25]
    )

    return render(
        request,
        'core/transfers.html',
        {
            'active_page': 'transfers',
            'memberships': memberships,
            'active_group': active_group,
            'my_membership': my_membership,
            'transfer_form': transfer_form,
            'recent_transfers': recent_transfers,
        },
    )
