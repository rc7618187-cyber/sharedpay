import uuid

from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction

from .models import AuditLog, CurrencyChoices, PaymentRequest, User, UserProfile


class RegistrationForm(forms.Form):
    first_name = forms.CharField(max_length=75, strip=True)
    last_name = forms.CharField(max_length=75, strip=True)
    email = forms.EmailField()
    phone_number = forms.CharField(max_length=32, strip=True)
    default_currency = forms.ChoiceField(choices=CurrencyChoices.choices)
    password = forms.CharField(widget=forms.PasswordInput)
    confirm_password = forms.CharField(widget=forms.PasswordInput)
    accept_terms = forms.BooleanField(
        error_messages={'required': 'You must accept the governance and compliance terms.'}
    )

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError('An account with this email address already exists.')
        return email

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get('password')
        confirm = cleaned.get('confirm_password')
        if password and confirm and password != confirm:
            self.add_error('confirm_password', 'Passwords do not match.')

        if password:
            temp_user = User(
                email=cleaned.get('email', ''),
                first_name=cleaned.get('first_name', ''),
                last_name=cleaned.get('last_name', ''),
            )
            try:
                validate_password(password, user=temp_user)
            except ValidationError as exc:
                self.add_error('password', exc)
        return cleaned

    @transaction.atomic
    def save(self, ip_address=None):
        email = self.cleaned_data['email']
        first_name = self.cleaned_data['first_name']
        last_name = self.cleaned_data['last_name']
        full_name = f'{first_name} {last_name}'.strip()
        username = f'sv_{uuid.uuid4().hex[:12]}'

        user = User.objects.create_user(
            username=username,
            email=email,
            password=self.cleaned_data['password'],
            first_name=first_name,
            last_name=last_name,
            is_email_verified=True,
        )
        UserProfile.objects.create(
            user=user,
            full_name=full_name,
            phone_number=self.cleaned_data['phone_number'],
            default_currency=self.cleaned_data['default_currency'],
        )
        AuditLog.objects.create(
            actor=user,
            action='USER_REGISTERED',
            target_model='User',
            target_id=str(user.id),
            ip_address=ip_address,
            after_state={'email': email, 'is_email_verified': True},
        )
        return user


class LoginForm(forms.Form):
    email = forms.EmailField()
    password = forms.CharField(widget=forms.PasswordInput)
    remember_me = forms.BooleanField(required=False)

    def __init__(self, request=None, *args, **kwargs):
        self.request = request
        self.user_cache = None
        self.unverified_user = None
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        email = (cleaned.get('email') or '').strip().lower()
        password = cleaned.get('password')

        if email and password:
            user = authenticate(self.request, username=email, password=password)
            if user is None:
                raise ValidationError('Invalid email or password. Please try again.')
            if not user.is_active:
                raise ValidationError('This account has been deactivated. Contact support.')
            self.user_cache = user
        return cleaned

    def get_user(self):
        return self.user_cache


class ForgotPasswordForm(forms.Form):
    email = forms.EmailField()

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()


class ResetPasswordForm(forms.Form):
    new_password = forms.CharField(widget=forms.PasswordInput)
    confirm_password = forms.CharField(widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        pwd = cleaned.get('new_password')
        confirm = cleaned.get('confirm_password')
        if pwd and confirm and pwd != confirm:
            self.add_error('confirm_password', 'Passwords do not match.')
        if pwd:
            try:
                validate_password(pwd, user=self.user)
            except ValidationError as exc:
                self.add_error('new_password', exc)
        return cleaned

    def save(self):
        self.user.set_password(self.cleaned_data['new_password'])
        self.user.save(update_fields=['password', 'updated_at'])
        return self.user


class ResendVerificationForm(forms.Form):
    email = forms.EmailField()

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()


class ProfileUpdateForm(forms.Form):
    full_name = forms.CharField(max_length=150, strip=True)
    email = forms.EmailField()
    phone_number = forms.CharField(max_length=32, strip=True, required=False)
    profile_picture = forms.ImageField(required=False)
    remove_picture = forms.BooleanField(required=False)

    def __init__(self, target_user, *args, **kwargs):
        self.target_user = target_user
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        if (
            User.objects.filter(email__iexact=email)
            .exclude(pk=self.target_user.pk)
            .exists()
        ):
            raise ValidationError('This email address is already in use by another account.')
        return email

    def clean_profile_picture(self):
        picture = self.cleaned_data.get('profile_picture')
        if picture:
            if picture.size > 2 * 1024 * 1024:
                raise ValidationError('Profile picture must be 2 MB or smaller.')
            from PIL import Image

            try:
                picture.seek(0)
                with Image.open(picture) as img:
                    img.verify()
                picture.seek(0)
                with Image.open(picture) as img:
                    fmt = (img.format or '').upper()
                    width, height = img.size
            except Exception as exc:
                raise ValidationError('Invalid or corrupted image file.') from exc

            if fmt not in {'PNG', 'JPEG', 'WEBP'}:
                raise ValidationError('Only PNG, JPEG, and WEBP images are allowed.')
            if width > 4096 or height > 4096:
                raise ValidationError('Image dimensions must not exceed 4096x4096 pixels.')

            ext = 'jpg' if fmt == 'JPEG' else fmt.lower()
            picture.name = f'{uuid.uuid4().hex}.{ext}'
            picture.seek(0)
        return picture


class AccountSettingsForm(forms.Form):
    TIMEZONE_CHOICES = [
        ('UTC', 'UTC (Coordinated Universal Time)'),
        ('America/New_York', 'Eastern Time (US & Canada)'),
        ('Europe/London', 'London (GMT/BST)'),
        ('Asia/Kolkata', 'India Standard Time (IST)'),
    ]

    default_currency = forms.ChoiceField(choices=CurrencyChoices.choices)
    timezone = forms.ChoiceField(choices=TIMEZONE_CHOICES)
    mfa_enabled = forms.BooleanField(required=False)
    notify_deposits = forms.BooleanField(required=False)
    notify_approvals = forms.BooleanField(required=False)
    notify_security = forms.BooleanField(required=False)
    payout_bank_name = forms.CharField(max_length=120, strip=True, required=False)
    payout_account_last4 = forms.CharField(max_length=4, strip=True, required=False)

    def clean_payout_account_last4(self):
        last4 = (self.cleaned_data.get('payout_account_last4') or '').strip()
        if last4 and (len(last4) != 4 or not last4.isdigit()):
            raise ValidationError('Account last 4 must be exactly 4 digits.')
        return last4


class PasswordUpdateForm(forms.Form):
    current_password = forms.CharField(widget=forms.PasswordInput)
    new_password = forms.CharField(widget=forms.PasswordInput)
    confirm_new_password = forms.CharField(widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        cur = self.cleaned_data['current_password']
        if not self.user.check_password(cur):
            raise ValidationError('Current password is incorrect.')
        return cur

    def clean(self):
        cleaned = super().clean()
        pwd = cleaned.get('new_password')
        confirm = cleaned.get('confirm_new_password')
        if pwd and confirm and pwd != confirm:
            self.add_error('confirm_new_password', 'New passwords do not match.')
        if pwd:
            try:
                validate_password(pwd, user=self.user)
            except ValidationError as exc:
                self.add_error('new_password', exc)
        return cleaned



class CreateGroupForm(forms.Form):
    name = forms.CharField(max_length=120, strip=True)
    currency = forms.ChoiceField(choices=CurrencyChoices.choices, initial=CurrencyChoices.USD)
    target_amount = forms.DecimalField(max_digits=19, decimal_places=4, min_value=0, required=False, initial=0)
    max_members = forms.IntegerField(min_value=2, max_value=10, required=False, initial=10)
    auto_approve_limit = forms.DecimalField(max_digits=19, decimal_places=4, min_value=0, initial=50)
    description = forms.CharField(max_length=500, strip=True, required=False)


class JoinGroupForm(forms.Form):
    invitation_code = forms.CharField(max_length=24, strip=True)


class InviteMemberForm(forms.Form):
    invited_email = forms.EmailField()
    assigned_role = forms.ChoiceField(
        choices=[
            ('MEMBER', 'Member'),
            ('ADMIN', 'Admin'),
            ('VIEWER', 'Viewer'),
        ]
    )


class SpendingLimitForm(forms.Form):
    auto_approve_limit = forms.DecimalField(max_digits=19, decimal_places=4, min_value=0)
    single_transaction_max = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    daily_payout_cap = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    weekly_payout_cap = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1, required=False)
    monthly_payout_cap = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    required_admin_approvals = forms.IntegerField(min_value=1, max_value=10, initial=1)
    allow_self_approval = forms.BooleanField(required=False)
    member_payments_enabled = forms.BooleanField(required=False)
    require_contribution_approval = forms.BooleanField(required=False)


class MemberPaymentControlForm(forms.Form):
    membership_id = forms.UUIDField()
    individual_spending_limit = forms.DecimalField(
        max_digits=19,
        decimal_places=4,
        min_value=0,
        required=False,
    )
    can_make_payments = forms.BooleanField(required=False)


class DepositForm(forms.Form):
    amount = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    payment_method = forms.ChoiceField(
        choices=[
            ('CARD', 'Debit / Credit Card (Instant)'),
            ('ACH', 'ACH Bank Transfer (Pending)'),
            ('WIRE', 'Instant Bank Wire'),
            ('UPI', 'UPI Instant'),
        ]
    )
    note = forms.CharField(max_length=255, strip=True, required=False)
    idempotency_key = forms.CharField(max_length=128, strip=True)


class PaymentRequestForm(forms.Form):
    group_id = forms.UUIDField()
    request_type = forms.ChoiceField(
        choices=[
            ('BANK_PAYOUT', 'Bank Payout'),
            ('BILL_PAY', 'Merchant / Bill Pay'),
            ('REIMBURSEMENT', 'Member Reimbursement'),
        ],
        required=False,
        initial='BANK_PAYOUT',
    )
    recipient_name = forms.CharField(max_length=150, strip=True)
    amount = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    payment_reason = forms.ChoiceField(
        choices=[('', '-- Select payment reason --')] + list(PaymentRequest.PaymentReason.choices),
        required=True,
        error_messages={'required': 'Please select a payment reason.'},
    )
    reason = forms.CharField(max_length=255, strip=True)
    payment_date = forms.DateField(required=True)
    receipt_reference = forms.CharField(max_length=255, strip=True, required=False)
    idempotency_key = forms.CharField(max_length=128, strip=True)

    def clean_request_type(self):
        return self.cleaned_data.get('request_type') or 'BANK_PAYOUT'


class RecurringPaymentForm(forms.Form):
    group_id = forms.UUIDField()
    title = forms.CharField(max_length=150, strip=True)
    recipient_or_rail = forms.CharField(max_length=150, strip=True)
    amount = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    payment_reason = forms.ChoiceField(
        choices=[('', '-- Select payment reason --')] + list(PaymentRequest.PaymentReason.choices),
        required=True,
        initial=PaymentRequest.PaymentReason.HOUSE_RENT,
    )
    description = forms.CharField(max_length=255, strip=True, required=False)
    frequency = forms.ChoiceField(
        choices=[
            ('WEEKLY', 'Weekly'),
            ('MONTHLY', 'Monthly'),
            ('QUARTERLY', 'Quarterly'),
            ('CUSTOM', 'Custom Interval (Days)'),
            ('BIWEEKLY', 'Bi-Weekly'),
        ],
        initial='MONTHLY',
    )
    custom_interval_days = forms.IntegerField(min_value=1, max_value=365, required=False)
    start_date = forms.DateField(required=True)
    end_date = forms.DateField(required=False)
    next_run_date = forms.DateField(required=False)

    def clean(self):
        cleaned = super().clean()
        freq = cleaned.get('frequency')
        custom_days = cleaned.get('custom_interval_days')
        start_date = cleaned.get('start_date')
        end_date = cleaned.get('end_date')
        next_run_date = cleaned.get('next_run_date') or start_date
        cleaned['next_run_date'] = next_run_date

        if freq == 'CUSTOM' and (not custom_days or custom_days < 1):
            self.add_error(
                'custom_interval_days',
                'Enter the number of days between payments for a custom interval.',
            )
        if start_date and end_date and end_date < start_date:
            self.add_error('end_date', 'End date cannot be earlier than start date.')
        if start_date and next_run_date and next_run_date < start_date:
            self.add_error(
                'next_run_date', 'Next payment date cannot be earlier than start date.'
            )
        if end_date and next_run_date and next_run_date > end_date:
            self.add_error('next_run_date', 'Next payment date cannot exceed the end date.')
        return cleaned


class GroupAnnouncementForm(forms.Form):
    group_id = forms.UUIDField()
    title = forms.CharField(max_length=120, strip=True)
    message = forms.CharField(max_length=1000, strip=True, widget=forms.Textarea)


class MfaCodeForm(forms.Form):
    code = forms.CharField(max_length=16, strip=True)

    def clean_code(self):
        raw = self.cleaned_data['code'].strip().replace(' ', '').replace('-', '')
        if len(raw) != 6 or not raw.isdigit():
            raise ValidationError('Enter a valid 6-digit authenticator code.')
        return raw


class InternalTransferForm(forms.Form):
    source_group_id = forms.UUIDField()
    destination_group_id = forms.UUIDField(required=False)
    destination_invite_code = forms.CharField(max_length=24, strip=True, required=False)
    recipient_email = forms.EmailField(required=False)
    amount = forms.DecimalField(max_digits=19, decimal_places=4, min_value=1)
    payment_reason = forms.ChoiceField(
        choices=[('', '-- Select transfer reason --')] + list(PaymentRequest.PaymentReason.choices),
        required=True,
        error_messages={'required': 'Please select a transfer reason.'},
    )
    description = forms.CharField(max_length=255, strip=True)
    idempotency_key = forms.CharField(max_length=128, strip=True)

    def clean(self):
        cleaned = super().clean()
        dest_id = cleaned.get('destination_group_id')
        dest_code = (cleaned.get('destination_invite_code') or '').strip()
        if not dest_id and not dest_code:
            self.add_error(
                'destination_group_id',
                'Select a destination shared account or enter a destination invitation code.',
            )
        if dest_id and cleaned.get('source_group_id') == dest_id:
            self.add_error(
                'destination_group_id',
                'Source and destination shared accounts must be different.',
            )
        return cleaned
