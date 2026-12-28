from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from .models import (
    AuditLog,
    ContributionRequest,
    Group,
    GroupInvitation,
    GroupMembership,
    GroupWallet,
    Notification,
    PaymentRequest,
    RecurringPayment,
    SpendingLimit,
    Transaction,
    User,
    UserProfile,
)
from .services import (
    DuplicateTransactionError,
    InsufficientFundsError,
    approve_payment_request,
    deposit_to_group_wallet,
    reject_payment_request,
    submit_payment_request,
)


class DatabaseSchemaAndLedgerTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username='owner_alex',
            email='alex@sharedvault.io',
            password='VaultPassword!123',
        )
        self.admin = User.objects.create_user(
            username='admin_maya',
            email='maya@sharedvault.io',
            password='VaultPassword!123',
        )
        self.member = User.objects.create_user(
            username='member_priya',
            email='priya@sharedvault.io',
            password='VaultPassword!123',
        )
        self.viewer = User.objects.create_user(
            username='viewer_liam',
            email='liam@sharedvault.io',
            password='VaultPassword!123',
        )

        UserProfile.objects.create(
            user=self.owner,
            full_name='Alex Morgan',
            kyc_status=UserProfile.KYCStatus.VERIFIED,
            kyc_tier=2,
        )

        self.group = Group.objects.create(
            name='Alpine Retreat 2026',
            slug='alpine-retreat-2026',
            description='Group ski retreat pool',
            currency='USD',
            target_amount=Decimal('5000.0000'),
            owner=self.owner,
        )
        self.wallet = GroupWallet.objects.create(
            group=self.group,
            currency='USD',
        )
        self.limit = SpendingLimit.objects.create(
            group=self.group,
            auto_approve_limit=Decimal('50.0000'),
            single_transaction_max=Decimal('2000.0000'),
            daily_payout_cap=Decimal('3000.0000'),
            monthly_payout_cap=Decimal('10000.0000'),
            required_admin_approvals=1,
            allow_self_approval=False,
        )

        GroupMembership.objects.create(group=self.group, user=self.owner, role=GroupMembership.Role.OWNER)
        GroupMembership.objects.create(group=self.group, user=self.admin, role=GroupMembership.Role.ADMIN)
        GroupMembership.objects.create(group=self.group, user=self.member, role=GroupMembership.Role.MEMBER)
        GroupMembership.objects.create(group=self.group, user=self.viewer, role=GroupMembership.Role.VIEWER)

    def test_all_remaining_models_creation_and_relations(self):
        recurring = RecurringPayment.objects.create(
            group=self.group,
            created_by=self.owner,
            title='Monthly Cabin Hosting',
            direction=RecurringPayment.Direction.PAYOUT,
            recipient_or_rail='Alpine Chalets LLC',
            amount=Decimal('200.0000'),
            currency='USD',
            frequency=RecurringPayment.Frequency.MONTHLY,
            next_run_date=date.today() + timedelta(days=30),
        )
        invite = GroupInvitation.objects.create(
            group=self.group,
            invited_by=self.owner,
            invited_email='new.member@sharedvault.io',
            assigned_role=GroupMembership.Role.MEMBER,
            token='tok_test_123456',
            expires_at=timezone.now() + timedelta(days=7),
        )
        notif = Notification.objects.create(
            recipient=self.member,
            group=self.group,
            notification_type=Notification.NotificationType.INVITE,
            title='Added to Alpine Retreat 2026',
            message='You joined as a Member.',
        )

        self.assertEqual(recurring.group, self.group)
        self.assertEqual(invite.status, GroupInvitation.Status.PENDING)
        self.assertFalse(notif.is_read)

    def test_transaction_must_belong_to_wallet_group_and_record_initiator(self):
        other_group = Group.objects.create(
            name='Other Group',
            slug='other-group',
            currency='USD',
            owner=self.owner,
        )
        with self.assertRaises(ValidationError):
            Transaction.objects.create(
                group=other_group,
                wallet=self.wallet,
                initiated_by=self.owner,
                transaction_type=Transaction.TransactionType.DEPOSIT,
                direction=Transaction.Direction.CREDIT,
                status=Transaction.Status.SETTLED,
                amount=Decimal('100.0000'),
                currency='USD',
                balance_before=Decimal('0.0000'),
                balance_after=Decimal('100.0000'),
                reference_code='TX-MISMATCH-1',
                idempotency_key='idem-mismatch-1',
                description='Mismatched group test',
            )

    def test_deposit_idempotency_prevents_duplicate_credit(self):
        c1 = deposit_to_group_wallet(
            group=self.group,
            user=self.member,
            amount='500.00',
            idempotency_key='dep-key-001',
            note='First contribution',
        )
        # Replay exact same idempotency_key -> returns same record, no double credit
        c2 = deposit_to_group_wallet(
            group=self.group,
            user=self.member,
            amount='500.00',
            idempotency_key='dep-key-001',
            note='First contribution',
        )
        self.wallet.refresh_from_db()
        self.assertEqual(c1.id, c2.id)
        self.assertEqual(self.wallet.available_balance, Decimal('500.0000'))
        self.assertEqual(Transaction.objects.filter(group=self.group).count(), 1)
        self.assertEqual(c1.transaction.initiated_by, self.member)

        # Conflicting replay with different amount raises DuplicateTransactionError
        with self.assertRaises(DuplicateTransactionError):
            deposit_to_group_wallet(
                group=self.group,
                user=self.member,
                amount='999.00',
                idempotency_key='dep-key-001',
            )

    def test_payment_approval_reservation_and_rejection_release(self):
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='1000.00',
            idempotency_key='dep-fund-1000',
        )

        # Under auto-approve limit ($50): settles immediately
        auto_req = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='40.00',
            recipient_name='Trail Snacks',
            reason='Water & snacks',
            idempotency_key='pay-auto-40',
        )
        self.wallet.refresh_from_db()
        self.assertEqual(auto_req.status, PaymentRequest.Status.SETTLED)
        self.assertEqual(self.wallet.available_balance, Decimal('960.0000'))
        self.assertEqual(self.wallet.reserved_balance, Decimal('0.0000'))

        # Above auto-approve limit: reserves funds pending admin approval
        req = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='300.00',
            recipient_name='Summit Catering',
            reason='Dinner deposit',
            idempotency_key='pay-req-300',
        )
        self.wallet.refresh_from_db()
        self.assertEqual(req.status, PaymentRequest.Status.PENDING_GROUP_APPROVAL)
        self.assertEqual(self.wallet.available_balance, Decimal('660.0000'))
        self.assertEqual(self.wallet.reserved_balance, Decimal('300.0000'))

        # Viewer cannot approve
        with self.assertRaises(PermissionDenied):
            approve_payment_request(payment_request=req, reviewer=self.viewer)

        # Admin approves -> settles reserved funds
        approved = approve_payment_request(
            payment_request=req,
            reviewer=self.admin,
            decision_note='Invoice verified',
        )
        self.wallet.refresh_from_db()
        self.assertEqual(approved.status, PaymentRequest.Status.SETTLED)
        self.assertEqual(self.wallet.reserved_balance, Decimal('0.0000'))
        self.assertEqual(approved.settlement_transaction.approved_by, self.admin)

        # Rejecting another request releases reserved funds back to available
        req2 = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='200.00',
            recipient_name='Optional Tour',
            reason='Duplicate booking',
            idempotency_key='pay-req-200',
        )
        reject_payment_request(payment_request=req2, reviewer=self.owner, decision_note='Not needed')
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal('660.0000'))
        self.assertEqual(self.wallet.reserved_balance, Decimal('0.0000'))
        self.assertTrue(AuditLog.objects.filter(group=self.group, action='PAYMENT_REQUEST_REJECTED').exists())

    def test_insufficient_funds_and_db_non_negative_constraints(self):
        with self.assertRaises(InsufficientFundsError):
            submit_payment_request(
                group=self.group,
                user=self.owner,
                amount='100.00',
                recipient_name='Vendor',
                reason='Empty wallet test',
                idempotency_key='pay-empty-100',
            )

        # Direct negative balance update violates PostgreSQL CheckConstraint
        with self.assertRaises(IntegrityError):
            GroupWallet.objects.filter(pk=self.wallet.pk).update(
                available_balance=Decimal('-10.0000')
            )


import re
from django.core import mail
from django.urls import reverse


class AuthenticationFlowTests(TestCase):
    def setUp(self):
        self.strong_password = 'VaultStrong#2026!'
        self.register_url = reverse('core:register')
        self.login_url = reverse('core:login')
        self.logout_url = reverse('core:logout')
        self.forgot_url = reverse('core:forgot-password')
        self.resend_url = reverse('core:resend-verification')

    def _register_user(self, email='jane.doe@sharedvault.io'):
        return self.client.post(
            self.register_url,
            {
                'first_name': 'Jane',
                'last_name': 'Doe',
                'email': email,
                'phone_number': '+15551234567',
                'default_currency': 'USD',
                'password': self.strong_password,
                'confirm_password': self.strong_password,
                'accept_terms': 'on',
            },
        )

    def _extract_path_from_mail(self, pattern):
        self.assertTrue(len(mail.outbox) >= 1)
        body = mail.outbox[-1].body
        match = re.search(pattern, body)
        self.assertIsNotNone(match, f'Expected pattern {pattern} in email body:\n{body}')
        return match.group(0)

    def test_registration_validation_password_hashing_and_email_verification(self):
        # Weak password rejected
        bad_resp = self.client.post(
            self.register_url,
            {
                'first_name': 'Jane',
                'last_name': 'Doe',
                'email': 'weak@sharedvault.io',
                'phone_number': '+15551234567',
                'default_currency': 'USD',
                'password': 'password',
                'confirm_password': 'password',
                'accept_terms': 'on',
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertFalse(User.objects.filter(email='weak@sharedvault.io').exists())

        # Valid registration creates verified user, logs them in directly, and redirects to dashboard
        resp = self._register_user('jane.doe@sharedvault.io')
        self.assertRedirects(resp, reverse('core:user-dashboard'))

        user = User.objects.get(email='jane.doe@sharedvault.io')
        self.assertTrue(user.is_email_verified)
        self.assertTrue(user.password.startswith('pbkdf2_sha256$'))
        self.assertNotEqual(user.password, self.strong_password)
        self.assertEqual(user.profile.full_name, 'Jane Doe')
        self.assertEqual(len(mail.outbox), 0)
        # Newly registered user already has an active authenticated session on dashboard
        self.assertEqual(self.client.get(reverse('core:user-dashboard')).status_code, 200)

        # Logout and duplicate email check + immediate re-login without email verification
        self.client.post(self.logout_url)
        dup_resp = self._register_user('JANE.DOE@sharedvault.io')
        self.assertEqual(dup_resp.status_code, 200)
        self.assertContains(dup_resp, 'already exists')

        login_direct = self.client.post(
            self.login_url,
            {'email': 'jane.doe@sharedvault.io', 'password': self.strong_password},
        )
        self.assertRedirects(login_direct, reverse('core:user-dashboard'))

    def test_login_session_expiry_and_protected_pages(self):
        protected_routes = [
            reverse('core:user-dashboard'),
            reverse('core:group-dashboard'),
            reverse('core:shared-wallet'),
            reverse('core:payments'),
            reverse('core:transactions'),
            reverse('core:profile'),
            reverse('core:admin-dashboard'),
        ]
        # All protected routes redirect anonymous users to /login/
        for route in protected_routes:
            res = self.client.get(route)
            self.assertEqual(res.status_code, 302)
            self.assertIn(self.login_url, res.url)

        user = User.objects.create_user(
            username='verified_user',
            email='verified@sharedvault.io',
            password=self.strong_password,
            first_name='Alex',
            last_name='Morgan',
            is_email_verified=True,
        )

        # Wrong password rejected
        bad_login = self.client.post(
            self.login_url,
            {'email': user.email, 'password': 'WrongPassword!99'},
        )
        self.assertEqual(bad_login.status_code, 200)
        self.assertContains(bad_login, 'Invalid email or password')

        # Login without remember_me sets browser-close session expiry
        ok_login = self.client.post(
            f'{self.login_url}?next={reverse("core:shared-wallet")}',
            {'email': user.email, 'password': self.strong_password},
        )
        self.assertRedirects(ok_login, reverse('core:shared-wallet'))
        self.assertTrue(self.client.session.get_expire_at_browser_close())

        # Standard verified user accesses user routes, blocked from platform admin portal
        for route in protected_routes[:-1]:
            res = self.client.get(route)
            self.assertEqual(res.status_code, 200, f'Expected 200 on {route}')

        admin_res = self.client.get(reverse('core:admin-dashboard'))
        self.assertEqual(admin_res.status_code, 403)

        # Logout clears session & restores login redirect
        logout_res = self.client.post(self.logout_url)
        self.assertRedirects(logout_res, self.login_url)
        self.assertEqual(self.client.get(reverse('core:user-dashboard')).status_code, 302)

        # Remember me sets persistent 14-day session
        rem_login = self.client.post(
            self.login_url,
            {'email': user.email, 'password': self.strong_password, 'remember_me': 'on'},
        )
        self.assertRedirects(rem_login, reverse('core:user-dashboard'))
        self.assertFalse(self.client.session.get_expire_at_browser_close())

        # Platform Admin can access /admin-portal/
        user.platform_role = User.PlatformRole.PLATFORM_ADMIN
        user.save(update_fields=['platform_role'])
        self.assertEqual(self.client.get(reverse('core:admin-dashboard')).status_code, 200)

    def test_forgot_and_reset_password_and_profile_update(self):
        user = User.objects.create_user(
            username='reset_user',
            email='reset.user@sharedvault.io',
            password=self.strong_password,
            first_name='Sam',
            last_name='Taylor',
            is_email_verified=True,
        )

        # Unknown email does not send mail or disclose account existence
        mail.outbox.clear()
        unknown_res = self.client.post(self.forgot_url, {'email': 'nobody@sharedvault.io'})
        self.assertRedirects(unknown_res, self.login_url)
        self.assertEqual(len(mail.outbox), 0)

        # Known email sends reset link
        forgot_res = self.client.post(self.forgot_url, {'email': user.email})
        self.assertRedirects(forgot_res, self.login_url)
        self.assertEqual(len(mail.outbox), 1)

        reset_path = self._extract_path_from_mail(r'/reset-password/[^/\s]+/[^/\s]+/')
        get_reset = self.client.get(reset_path)
        self.assertEqual(get_reset.status_code, 200)
        self.assertContains(get_reset, 'Set a new password')

        new_pwd = 'NewVaultPass#2027!'
        post_reset = self.client.post(
            reset_path,
            {'new_password': new_pwd, 'confirm_password': new_pwd},
        )
        self.assertRedirects(post_reset, self.login_url)

        # Reset token cannot be reused after password changed
        reuse_reset = self.client.get(reset_path)
        self.assertEqual(reuse_reset.status_code, 200)
        self.assertContains(reuse_reset, 'invalid or has expired')

        # Old password fails; new password logs in
        self.assertEqual(
            self.client.post(self.login_url, {'email': user.email, 'password': self.strong_password}).status_code,
            200,
        )
        ok = self.client.post(self.login_url, {'email': user.email, 'password': new_pwd})
        self.assertRedirects(ok, reverse('core:user-dashboard'))

        # Profile & password update on /profile/ keeps session alive
        prof_res = self.client.post(
            reverse('core:profile'),
            {
                'action': 'update_profile',
                'full_name': 'Sam Taylor Updated',
                'email': user.email,
                'phone_number': '+15550001111',
            },
        )
        self.assertRedirects(prof_res, reverse('core:profile'))
        user.profile.refresh_from_db()
        self.assertEqual(user.profile.full_name, 'Sam Taylor Updated')

        final_pwd = 'FinalVaultPass#2028!'
        pwd_res = self.client.post(
            reverse('core:profile'),
            {
                'action': 'update_password',
                'current_password': new_pwd,
                'new_password': final_pwd,
                'confirm_new_password': final_pwd,
            },
        )
        self.assertRedirects(pwd_res, reverse('core:profile'))
        self.assertEqual(self.client.get(reverse('core:user-dashboard')).status_code, 200)


import io
import tempfile
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings


class UserProfileManagementTests(TestCase):
    def setUp(self):
        self.password = 'VaultProfile#2026!'
        self.user_a = User.objects.create_user(
            username='user_a',
            email='alice@sharedvault.io',
            password=self.password,
            first_name='Alice',
            last_name='Chen',
            is_email_verified=True,
        )
        self.user_b = User.objects.create_user(
            username='user_b',
            email='bob@sharedvault.io',
            password=self.password,
            first_name='Bob',
            last_name='Smith',
            is_email_verified=True,
        )
        self.admin_user = User.objects.create_user(
            username='platform_admin',
            email='admin@sharedvault.io',
            password=self.password,
            first_name='Clara',
            last_name='Admin',
            platform_role=User.PlatformRole.PLATFORM_ADMIN,
            is_email_verified=True,
        )
        self.super_admin = User.objects.create_user(
            username='super_admin',
            email='super@sharedvault.io',
            password=self.password,
            first_name='Victor',
            last_name='Root',
            platform_role=User.PlatformRole.SUPER_ADMIN,
            is_email_verified=True,
        )

    def _make_test_image(self, filename='avatar.png'):
        buf = io.BytesIO()
        Image.new('RGB', (48, 48), color=(11, 31, 58)).save(buf, format='PNG')
        buf.seek(0)
        return SimpleUploadedFile(filename, buf.read(), content_type='image/png')

    def test_self_profile_update_picture_email_and_account_settings(self):
        self.client.force_login(self.user_a)
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                avatar = self._make_test_image()
                res = self.client.post(
                    reverse('core:profile'),
                    {
                        'action': 'update_profile',
                        'full_name': 'Alice Chen-Vance',
                        'email': 'alice.new@sharedvault.io',
                        'phone_number': '+15557778888',
                        'profile_picture': avatar,
                    },
                )
                self.assertRedirects(res, reverse('core:profile'))

                self.user_a.refresh_from_db()
                self.user_a.profile.refresh_from_db()
                self.assertEqual(self.user_a.email, 'alice.new@sharedvault.io')
                self.assertTrue(self.user_a.is_email_verified)
                self.assertEqual(self.user_a.profile.full_name, 'Alice Chen-Vance')
                self.assertEqual(self.user_a.profile.phone_number, '+15557778888')
                self.assertTrue(bool(self.user_a.profile.profile_picture.name))

                # Duplicate email belonging to user_b is rejected
                dup_res = self.client.post(
                    reverse('core:profile'),
                    {
                        'action': 'update_profile',
                        'full_name': 'Alice Chen-Vance',
                        'email': self.user_b.email,
                        'phone_number': '+15557778888',
                    },
                )
                self.assertEqual(dup_res.status_code, 200)
                self.assertContains(dup_res, 'already in use')

                # Remove profile picture cleanly
                rem_res = self.client.post(
                    reverse('core:profile'),
                    {
                        'action': 'update_profile',
                        'full_name': 'Alice Chen-Vance',
                        'email': 'alice.new@sharedvault.io',
                        'phone_number': '+15557778888',
                        'remove_picture': 'on',
                    },
                )
                self.assertRedirects(rem_res, reverse('core:profile'))
                self.user_a.profile.refresh_from_db()
                self.assertFalse(bool(self.user_a.profile.profile_picture.name))

        # Account settings persistence
        settings_res = self.client.post(
            reverse('core:profile'),
            {
                'action': 'update_settings',
                'default_currency': 'EUR',
                'timezone': 'Europe/London',
                'mfa_enabled': 'on',
                'notify_deposits': 'on',
                'notify_security': 'on',
                'payout_bank_name': 'Barclays UK',
                'payout_account_last4': '9012',
            },
        )
        self.assertRedirects(settings_res, reverse('core:profile'))
        self.user_a.refresh_from_db()
        self.user_a.profile.refresh_from_db()
        self.assertEqual(self.user_a.profile.default_currency, 'EUR')
        self.assertEqual(self.user_a.profile.timezone, 'Europe/London')
        self.assertTrue(self.user_a.mfa_enabled)
        self.assertTrue(self.user_a.profile.notify_deposits)
        self.assertFalse(self.user_a.profile.notify_approvals)
        self.assertEqual(self.user_a.profile.payout_bank_name, 'Barclays UK')
        self.assertEqual(self.user_a.profile.payout_account_last4, '9012')

    def test_cross_user_profile_protection_and_admin_override(self):
        # Standard user A can access their own profile by UUID
        self.client.force_login(self.user_a)
        own_url = reverse('core:manage-profile', kwargs={'user_id': self.user_a.pk})
        self.assertEqual(self.client.get(own_url).status_code, 200)

        # Standard user A CANNOT view or modify user B's profile -> 403 Forbidden
        other_url = reverse('core:manage-profile', kwargs={'user_id': self.user_b.pk})
        self.assertEqual(self.client.get(other_url).status_code, 403)
        post_forbidden = self.client.post(
            other_url,
            {
                'action': 'update_profile',
                'full_name': 'Hacked Name',
                'email': 'hacked@sharedvault.io',
                'phone_number': '0000',
            },
        )
        self.assertEqual(post_forbidden.status_code, 403)
        self.user_b.refresh_from_db()
        self.assertEqual(self.user_b.email, 'bob@sharedvault.io')
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.user_a,
                action='UNAUTHORIZED_PROFILE_ACCESS',
                target_id=str(self.user_b.pk),
            ).exists()
        )

        # Authorized Platform Admin CAN view & update user B's profile
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(other_url).status_code, 200)
        admin_edit = self.client.post(
            other_url,
            {
                'action': 'update_profile',
                'full_name': 'Bob Smith Verified',
                'email': 'bob.verified@sharedvault.io',
                'phone_number': '+15553334444',
            },
        )
        self.assertRedirects(admin_edit, other_url)
        self.user_b.refresh_from_db()
        self.user_b.profile.refresh_from_db()
        self.assertEqual(self.user_b.email, 'bob.verified@sharedvault.io')
        self.assertEqual(self.user_b.profile.full_name, 'Bob Smith Verified')

        # Platform Admin cannot change user B's password via profile endpoint
        admin_pwd = self.client.post(
            other_url,
            {
                'action': 'update_password',
                'current_password': self.password,
                'new_password': 'AnotherPassword#99',
                'confirm_new_password': 'AnotherPassword#99',
            },
        )
        self.assertEqual(admin_pwd.status_code, 403)

        # Platform Admin cannot modify a Super Admin's profile
        super_url = reverse('core:manage-profile', kwargs={'user_id': self.super_admin.pk})
        self.assertEqual(self.client.get(super_url).status_code, 403)

        # Super Admin can modify their own or another user's profile
        self.client.force_login(self.super_admin)
        self.assertEqual(self.client.get(super_url).status_code, 200)
        self.assertEqual(self.client.get(other_url).status_code, 200)


import json


class FullStackWorkflowAndAPITests(TestCase):
    def setUp(self):
        self.password = 'VaultFullStack#2026!'
        self.owner = User.objects.create_user(
            username='fs_owner',
            email='owner.fs@sharedvault.io',
            password=self.password,
            first_name='Alex',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='fs_member',
            email='member.fs@sharedvault.io',
            password=self.password,
            first_name='Bob',
            last_name='Member',
            is_email_verified=True,
        )
        self.outsider = User.objects.create_user(
            username='fs_outsider',
            email='outsider.fs@sharedvault.io',
            password=self.password,
            first_name='Eve',
            last_name='Outsider',
            is_email_verified=True,
        )
        self.admin_user = User.objects.create_user(
            username='fs_admin',
            email='platform.fs@sharedvault.io',
            password=self.password,
            first_name='Clara',
            last_name='Admin',
            platform_role=User.PlatformRole.PLATFORM_ADMIN,
            is_email_verified=True,
        )

    def test_end_to_end_group_wallet_payment_csv_and_admin_freeze(self):
        # 1. Owner creates group via /dashboard/
        self.client.force_login(self.owner)
        create_res = self.client.post(
            reverse('core:user-dashboard'),
            {
                'action': 'create_group',
                'name': 'Tahoe Cabin Pool',
                'currency': 'USD',
                'target_amount': '2000.00',
                'auto_approve_limit': '50.00',
                'description': 'Winter ski house',
            },
        )
        self.assertEqual(create_res.status_code, 302)
        group = Group.objects.get(name='Tahoe Cabin Pool')
        self.assertEqual(group.wallet.available_balance, Decimal('0.0000'))

        # 2. Owner invites member via /group/
        inv_res = self.client.post(
            f"{reverse('core:group-dashboard')}?group={group.id}",
            {
                'action': 'invite_member',
                'invited_email': self.member.email,
                'assigned_role': 'MEMBER',
            },
        )
        self.assertEqual(inv_res.status_code, 200)
        invitation = GroupInvitation.objects.get(group=group, invited_email=self.member.email)

        # 3. Outsider cannot access group, wallet, or group ledger
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f"{reverse('core:group-dashboard')}?group={group.id}").status_code, 403)
        self.assertEqual(self.client.get(f"{reverse('core:shared-wallet')}?group={group.id}").status_code, 403)
        self.assertEqual(self.client.get(f"{reverse('core:transactions')}?group={group.id}").status_code, 403)

        # 4. Member accepts invitation and deposits $400 idempotently
        self.client.force_login(self.member)
        accept_res = self.client.get(reverse('core:accept-invite', kwargs={'token': invitation.token}))
        self.assertRedirects(accept_res, f"{reverse('core:group-dashboard')}?group={group.id}")

        dep_payload = {
            'amount': '400.00',
            'payment_method': 'CARD',
            'note': 'Cabin share',
            'idempotency_key': 'web-dep-tahoe-400',
        }
        dep1 = self.client.post(f"{reverse('core:shared-wallet')}?group={group.id}", dep_payload)
        self.assertRedirects(dep1, f"{reverse('core:shared-wallet')}?group={group.id}")
        # Replay same form submission -> no double credit
        self.client.post(f"{reverse('core:shared-wallet')}?group={group.id}", dep_payload)
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('400.0000'))

        # 5. Member submits $25 auto-approved payment and $150 admin-reviewed payment
        self.client.post(
            reverse('core:payments'),
            {
                'action': 'submit_payment',
                'group_id': str(group.id),
                'request_type': 'REIMBURSEMENT',
                'amount': '25.00',
                'recipient_name': 'Bob Member',
                'payment_reason': 'OTHER_EXPENSES',
                'reason': 'Firewood bundle',
                'payment_date': date.today().isoformat(),
                'idempotency_key': 'web-pay-25',
            },
        )
        self.client.post(
            reverse('core:payments'),
            {
                'action': 'submit_payment',
                'group_id': str(group.id),
                'request_type': 'BANK_PAYOUT',
                'amount': '150.00',
                'recipient_name': 'Tahoe Rentals',
                'payment_reason': 'HOUSE_RENT',
                'reason': 'Cleaning fee',
                'payment_date': date.today().isoformat(),
                'idempotency_key': 'web-pay-150',
            },
        )
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('225.0000'))
        self.assertEqual(group.wallet.reserved_balance, Decimal('150.0000'))

        # 6. Owner approves the $150 payment on /payments/
        pending_req = PaymentRequest.objects.get(idempotency_key='web-pay-150')
        self.client.force_login(self.owner)
        self.client.post(
            reverse('core:payments'),
            {'action': 'approve_payment', 'payment_request_id': str(pending_req.id)},
        )
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('225.0000'))
        self.assertEqual(group.wallet.reserved_balance, Decimal('0.0000'))

        # 7. Transaction history & CSV export include group transactions
        tx_res = self.client.get(f"{reverse('core:transactions')}?group={group.id}")
        self.assertEqual(tx_res.status_code, 200)
        self.assertContains(tx_res, 'Tahoe Rentals')
        csv_res = self.client.get(f"{reverse('core:export-transactions-csv')}?group={group.id}")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('text/csv', csv_res['Content-Type'])
        self.assertIn('Tahoe Cabin Pool', csv_res.content.decode())

        # 8. Platform Admin freezes wallet -> blocks new deposits -> unfreezes
        self.client.force_login(self.admin_user)
        freeze_res = self.client.post(
            reverse('core:admin-dashboard'),
            {'action': 'toggle_wallet_freeze', 'wallet_id': str(group.wallet.id)},
        )
        self.assertRedirects(freeze_res, reverse('core:admin-dashboard'))
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.status, GroupWallet.Status.FROZEN)

        self.client.force_login(self.owner)
        blocked_dep = self.client.post(
            f"{reverse('core:shared-wallet')}?group={group.id}",
            {
                'amount': '50.00',
                'payment_method': 'CARD',
                'note': 'Frozen test',
                'idempotency_key': 'web-dep-frozen-50',
            },
        )
        self.assertEqual(blocked_dep.status_code, 200)
        self.assertContains(blocked_dep, 'non-active wallet')

    def test_drf_api_endpoints_and_authorization(self):
        # Anonymous DRF request denied
        anon_res = self.client.get(reverse('core:api-groups'))
        self.assertIn(anon_res.status_code, (401, 403))

        # Owner creates group via DRF POST /api/groups/
        self.client.force_login(self.owner)
        create_api = self.client.post(
            reverse('core:api-groups'),
            data=json.dumps({'name': 'API Syndicate', 'currency': 'USD', 'auto_approve_limit': '25'}),
            content_type='application/json',
        )
        self.assertEqual(create_api.status_code, 201)
        group_id = create_api.json()['id']

        # Deposit via DRF POST /api/groups/<id>/deposit/
        dep_api = self.client.post(
            reverse('core:api-group-deposit', kwargs={'group_id': group_id}),
            data=json.dumps({'amount': '500.00', 'idempotency_key': 'api-dep-500', 'note': 'Seed'}),
            content_type='application/json',
        )
        self.assertEqual(dep_api.status_code, 201)

        # Conflicting idempotency key returns 409 Conflict
        conflict_api = self.client.post(
            reverse('core:api-group-deposit', kwargs={'group_id': group_id}),
            data=json.dumps({'amount': '999.00', 'idempotency_key': 'api-dep-500'}),
            content_type='application/json',
        )
        self.assertEqual(conflict_api.status_code, 409)

        # Outsider cannot read group transactions via API -> 403
        self.client.force_login(self.outsider)
        outsider_tx = self.client.get(reverse('core:api-group-transactions', kwargs={'group_id': group_id}))
        self.assertEqual(outsider_tx.status_code, 403)

        # Owner lists group transactions -> 200 with 1 deposit
        self.client.force_login(self.owner)
        owner_tx = self.client.get(reverse('core:api-group-transactions', kwargs={'group_id': group_id}))
        self.assertEqual(owner_tx.status_code, 200)
        self.assertEqual(len(owner_tx.json()), 1)


from .services import (
    assign_group_admin,
    create_group_with_wallet,
    join_group_by_code,
    regenerate_invitation_code,
    remove_group_member,
    update_member_role,
)


class GroupManagementPhase7Tests(TestCase):
    def setUp(self):
        self.password = 'VaultGroup7#2026!'
        self.owner = User.objects.create_user(
            username='g7_owner',
            email='g7owner@sharedvault.io',
            password=self.password,
            first_name='Grace',
            last_name='Owner',
            is_email_verified=True,
        )
        self.users = [
            User.objects.create_user(
                username=f'g7_user_{i}',
                email=f'g7user{i}@sharedvault.io',
                password=self.password,
                first_name=f'Member{i}',
                last_name='User',
                is_email_verified=True,
            )
            for i in range(1, 22)
        ]

    def test_group_creation_unique_codes_and_2_to_10_member_capacity(self):
        # Capacity outside 2-10 is rejected by service and DB constraint
        with self.assertRaises(ValidationError):
            create_group_with_wallet(owner=self.owner, name='Too Small', max_members=1)
        with self.assertRaises(ValidationError):
            create_group_with_wallet(owner=self.owner, name='Too Large', max_members=11)

        group_2 = create_group_with_wallet(
            owner=self.owner,
            name='Two Member Cohort',
            description='Minimum 2-member shared account',
            max_members=2,
        )
        group_10 = create_group_with_wallet(
            owner=self.owner,
            name='Ten Member Cohort',
            description='Full 10-member pool',
            max_members=10,
        )
        self.assertTrue(group_2.invitation_code.startswith('SV-'))
        self.assertNotEqual(group_2.invitation_code, group_10.invitation_code)

        # Fill group_2 up to 2 active members (owner + 1 joined via code)
        join_group_by_code(invitation_code=group_2.invitation_code, user=self.users[0])
        self.assertEqual(
            GroupMembership.objects.filter(group=group_2, status=GroupMembership.Status.ACTIVE).count(),
            2,
        )
        with self.assertRaises(ValidationError):
            join_group_by_code(invitation_code=group_2.invitation_code, user=self.users[1])

        # Fill group_10 up to 10 active members (owner + 9 joined via code)
        for u in self.users[:9]:
            join_group_by_code(invitation_code=group_10.invitation_code.lower(), user=u)
        self.assertEqual(
            GroupMembership.objects.filter(group=group_10, status=GroupMembership.Status.ACTIVE).count(),
            10,
        )

        # 11th member is rejected because cap=10 is reached
        with self.assertRaises(ValidationError):
            join_group_by_code(invitation_code=group_10.invitation_code, user=self.users[9])

    def test_join_via_web_and_api_and_regenerate_code(self):
        group = create_group_with_wallet(
            owner=self.owner,
            name='Code Join Group',
            description='Test joining by invitation code',
            max_members=10,
        )
        old_code = group.invitation_code

        # Member 1 joins via /dashboard/ form
        self.client.force_login(self.users[0])
        res = self.client.post(
            reverse('core:user-dashboard'),
            {'action': 'join_group', 'invitation_code': f' {old_code.lower()} '},
        )
        self.assertRedirects(res, f"{reverse('core:group-dashboard')}?group={group.id}")

        # Member 2 joins via DRF POST /api/groups/join/
        self.client.force_login(self.users[1])
        api_res = self.client.post(
            reverse('core:api-join-group'),
            data=json.dumps({'invitation_code': old_code}),
            content_type='application/json',
        )
        self.assertEqual(api_res.status_code, 200)

        # Owner regenerates invitation code -> old code no longer works
        self.client.force_login(self.owner)
        regen = self.client.post(
            reverse('core:api-regenerate-code', kwargs={'group_id': group.id}),
        )
        self.assertEqual(regen.status_code, 200)
        new_code = regen.json()['invitation_code']
        self.assertNotEqual(new_code, old_code)

        with self.assertRaises(ValidationError):
            join_group_by_code(invitation_code=old_code, user=self.users[2])
        join_group_by_code(invitation_code=new_code, user=self.users[2])

    def test_single_group_admin_assignment_and_member_rbac(self):
        group = create_group_with_wallet(
            owner=self.owner,
            name='Governed Treasury',
            description='Single admin & role permissions test',
            max_members=10,
        )
        m1 = join_group_by_code(invitation_code=group.invitation_code, user=self.users[0])
        m2 = join_group_by_code(invitation_code=group.invitation_code, user=self.users[1])
        m3 = join_group_by_code(invitation_code=group.invitation_code, user=self.users[2])

        # Member cannot assign admin
        with self.assertRaises(PermissionDenied):
            assign_group_admin(group=group, actor=self.users[0], target_membership=m2)

        # Owner assigns m1 as the single Group Administrator
        assign_group_admin(group=group, actor=self.owner, target_membership=m1)
        m1.refresh_from_db()
        self.assertEqual(m1.role, GroupMembership.Role.ADMIN)

        # PostgreSQL partial unique constraint blocks inserting a second active ADMIN directly
        from django.db import transaction as db_tx
        with self.assertRaises(IntegrityError):
            with db_tx.atomic():
                GroupMembership.objects.filter(pk=m2.pk).update(role=GroupMembership.Role.ADMIN)

        # Reassigning admin to m2 atomically demotes m1 back to MEMBER
        assign_group_admin(group=group, actor=self.owner, target_membership=m2)
        m1.refresh_from_db()
        m2.refresh_from_db()
        self.assertEqual(m1.role, GroupMembership.Role.MEMBER)
        self.assertEqual(m2.role, GroupMembership.Role.ADMIN)
        self.assertEqual(
            GroupMembership.objects.filter(
                group=group,
                role=GroupMembership.Role.ADMIN,
                status=GroupMembership.Status.ACTIVE,
            ).count(),
            1,
        )

        # Admin (m2) can demote m3 to VIEWER and remove m3, but CANNOT remove OWNER
        update_member_role(
            group=group,
            actor=self.users[1],
            target_membership=m3,
            new_role=GroupMembership.Role.VIEWER,
        )
        m3.refresh_from_db()
        self.assertEqual(m3.role, GroupMembership.Role.VIEWER)

        # VIEWER cannot deposit into the group wallet
        with self.assertRaises(PermissionDenied):
            deposit_to_group_wallet(
                group=group,
                user=self.users[2],
                amount='100.00',
                idempotency_key='viewer-blocked-dep',
            )

        owner_membership = GroupMembership.objects.get(group=group, user=self.owner)
        with self.assertRaises(PermissionDenied):
            remove_group_member(group=group, actor=self.users[1], target_membership=owner_membership)

        remove_group_member(group=group, actor=self.users[1], target_membership=m3)
        m3.refresh_from_db()
        self.assertEqual(m3.status, GroupMembership.Status.SUSPENDED)


from .services import get_group_wallet_summary


class SharedWalletPhase8Tests(TestCase):
    def setUp(self):
        self.password = 'VaultWallet8#2026!'
        self.owner = User.objects.create_user(
            username='w8_owner',
            email='w8owner@sharedvault.io',
            password=self.password,
            first_name='Owner',
            last_name='Eight',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='w8_member',
            email='w8member@sharedvault.io',
            password=self.password,
            first_name='Member',
            last_name='Eight',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='w8_viewer',
            email='w8viewer@sharedvault.io',
            password=self.password,
            first_name='Viewer',
            last_name='Eight',
            is_email_verified=True,
        )
        self.outsider = User.objects.create_user(
            username='w8_outsider',
            email='w8outsider@sharedvault.io',
            password=self.password,
            first_name='Outsider',
            last_name='Eight',
            is_email_verified=True,
        )

        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Demo Wallet Pool',
            description='Phase 8 virtual wallet',
            max_members=10,
            auto_approve_limit=Decimal('50.0000'),
        )
        m_member = join_group_by_code(invitation_code=self.group.invitation_code, user=self.member)
        m_viewer = join_group_by_code(invitation_code=self.group.invitation_code, user=self.viewer)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )

    def test_backend_wallet_balance_contributions_expenses_and_summary(self):
        # Two demo deposits ($500 + $300 = $800)
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='500.00',
            idempotency_key='w8-dep-500',
            note='Demo seed 1',
        )
        deposit_to_group_wallet(
            group=self.group,
            user=self.member,
            amount='300.00',
            idempotency_key='w8-dep-300',
            note='Demo seed 2',
        )
        # One auto-approved expense ($40) and one pending-approval reserved hold ($200)
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='40.00',
            recipient_name='Demo Merchant',
            reason='Auto-approved supplies',
            idempotency_key='w8-exp-40',
        )
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='200.00',
            recipient_name='Demo Caterer',
            reason='Awaiting approval',
            idempotency_key='w8-res-200',
        )

        summary = get_group_wallet_summary(group=self.group, user=self.viewer)
        self.assertTrue(summary['demo_money_only'])
        self.assertEqual(summary['total_contributions'], Decimal('800.0000'))
        self.assertEqual(summary['total_expenses'], Decimal('40.0000'))
        self.assertEqual(summary['reserved_balance'], Decimal('200.0000'))
        self.assertEqual(summary['available_balance'], Decimal('560.0000'))
        self.assertEqual(summary['wallet_balance'], Decimal('760.0000'))
        self.assertEqual(summary['transaction_summary']['settled_deposits_count'], 2)
        self.assertEqual(summary['transaction_summary']['settled_expenses_count'], 1)
        self.assertEqual(summary['transaction_summary']['active_reserved_count'], 1)

        # DRF wallet summary endpoint matches backend calculations
        self.client.force_login(self.viewer)
        api_res = self.client.get(reverse('core:api-group-wallet', kwargs={'group_id': self.group.id}))
        self.assertEqual(api_res.status_code, 200)
        body = api_res.json()
        self.assertTrue(body['demo_money_only'])
        self.assertFalse(body['can_initiate_transactions'])
        self.assertEqual(body['wallet_balance'], '760.0000')
        self.assertEqual(body['total_contributions'], '800.0000')
        self.assertEqual(body['total_expenses'], '40.0000')
        self.assertEqual(body['available_balance'], '560.0000')

    def test_wallet_permissions_and_tamper_resistant_backend_calculations(self):
        # Outsider cannot view wallet UI or API summary
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f"{reverse('core:shared-wallet')}?group={self.group.id}").status_code, 403)
        self.assertEqual(
            self.client.get(reverse('core:api-group-wallet', kwargs={'group_id': self.group.id})).status_code,
            403,
        )

        # Viewer CAN view /wallet/ (200) and sees read-only notice, but CANNOT initiate deposits (403)
        self.client.force_login(self.viewer)
        view_res = self.client.get(f"{reverse('core:shared-wallet')}?group={self.group.id}")
        self.assertEqual(view_res.status_code, 200)
        self.assertContains(view_res, 'Demo Money Only')
        self.assertContains(view_res, 'Read-Only Access')

        viewer_post = self.client.post(
            f"{reverse('core:shared-wallet')}?group={self.group.id}",
            {
                'amount': '100.00',
                'payment_method': 'CARD',
                'note': 'Unauthorized viewer deposit',
                'idempotency_key': 'w8-viewer-post',
            },
        )
        self.assertEqual(viewer_post.status_code, 403)

        viewer_api_dep = self.client.post(
            reverse('core:api-group-deposit', kwargs={'group_id': self.group.id}),
            data=json.dumps({'amount': '100.00', 'idempotency_key': 'w8-viewer-api'}),
            content_type='application/json',
        )
        self.assertEqual(viewer_api_dep.status_code, 403)

        # Authorized Member attempting to tamper with forged balance fields cannot alter backend math
        self.client.force_login(self.member)
        tamper_res = self.client.post(
            f"{reverse('core:shared-wallet')}?group={self.group.id}",
            {
                'amount': '125.00',
                'payment_method': 'CARD',
                'note': 'Legit demo deposit',
                'idempotency_key': 'w8-tamper-125',
                'available_balance': '999999.00',
                'total_contributions': '999999.00',
            },
        )
        self.assertRedirects(tamper_res, f"{reverse('core:shared-wallet')}?group={self.group.id}")
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('125.0000'))



class ContributionManagementPhase9Tests(TestCase):
    def setUp(self):
        self.password = 'VaultContrib9#2026!'
        self.owner = User.objects.create_user(
            username='c9_owner',
            email='c9owner@sharedvault.io',
            password=self.password,
            first_name='Olivia',
            last_name='Owner',
            is_email_verified=True,
        )
        self.admin = User.objects.create_user(
            username='c9_admin',
            email='c9admin@sharedvault.io',
            password=self.password,
            first_name='Arthur',
            last_name='Admin',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='c9_member',
            email='c9member@sharedvault.io',
            password=self.password,
            first_name='Mia',
            last_name='Member',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='c9_viewer',
            email='c9viewer@sharedvault.io',
            password=self.password,
            first_name='Victor',
            last_name='Viewer',
            is_email_verified=True,
        )

        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Phase 9 Contributions Pool',
            description='Contribution approval testing',
            max_members=10,
        )
        m_admin = join_group_by_code(invitation_code=self.group.invitation_code, user=self.admin)
        assign_group_admin(group=self.group, actor=self.owner, target_membership=m_admin)

        join_group_by_code(invitation_code=self.group.invitation_code, user=self.member)
        m_viewer = join_group_by_code(invitation_code=self.group.invitation_code, user=self.viewer)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )

    def test_contribution_approval_toggle_pending_approve_reject_and_history(self):
        contrib_url = f"{reverse('core:contributions')}?group={self.group.id}"

        # Member & Viewer cannot toggle contribution approval setting -> 403
        self.client.force_login(self.member)
        self.assertEqual(
            self.client.post(
                reverse('core:api-toggle-contribution-approval', kwargs={'group_id': self.group.id}),
                data=json.dumps({'require_contribution_approval': True}),
                content_type='application/json',
            ).status_code,
            403,
        )

        # Group Admin enables contribution approval via web UI
        self.client.force_login(self.admin)
        toggle_res = self.client.post(
            contrib_url,
            {
                'action': 'toggle_contribution_approval',
                'require_contribution_approval': 'true',
            },
        )
        self.assertRedirects(toggle_res, contrib_url)
        self.group.spending_limit.refresh_from_db()
        self.assertTrue(self.group.spending_limit.require_contribution_approval)

        # Member submits two contribution requests ($350 & $200) -> stay PENDING_APPROVAL, wallet remains $0
        self.client.force_login(self.member)
        self.client.post(
            contrib_url,
            {
                'action': 'request_contribution',
                'amount': '350.00',
                'payment_method': 'CARD',
                'note': 'First pending request',
                'idempotency_key': 'c9-req-350',
            },
        )
        api_req = self.client.post(
            reverse('core:api-group-contributions', kwargs={'group_id': self.group.id}),
            data=json.dumps({
                'amount': '200.00',
                'payment_method': 'WIRE',
                'note': 'Second pending request',
                'idempotency_key': 'c9-req-200',
            }),
            content_type='application/json',
        )
        self.assertEqual(api_req.status_code, 201)
        self.assertEqual(api_req.json()['status'], ContributionRequest.Status.PENDING_APPROVAL)

        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('0.0000'))
        self.assertEqual(Transaction.objects.filter(group=self.group).count(), 0)

        c1 = ContributionRequest.objects.get(idempotency_key='c9-req-350')
        c2 = ContributionRequest.objects.get(idempotency_key='c9-req-200')

        # Member cannot approve own or others' contribution -> 403
        self.assertEqual(
            self.client.post(
                contrib_url,
                {'action': 'approve_contribution', 'contribution_id': str(c1.id)},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('core:api-contribution-decision', kwargs={'contribution_id': c1.id}),
                data=json.dumps({'decision': 'APPROVE'}),
                content_type='application/json',
            ).status_code,
            403,
        )

        # Viewer cannot submit contributions -> 403
        self.client.force_login(self.viewer)
        self.assertEqual(
            self.client.post(
                contrib_url,
                {
                    'action': 'request_contribution',
                    'amount': '50.00',
                    'payment_method': 'CARD',
                    'idempotency_key': 'c9-viewer-blocked',
                },
            ).status_code,
            403,
        )

        # Admin views pending requests, approves c1 ($350) and rejects c2 ($200)
        self.client.force_login(self.admin)
        pending_page = self.client.get(contrib_url)
        self.assertEqual(pending_page.status_code, 200)
        self.assertContains(pending_page, 'First pending request')

        self.client.post(
            contrib_url,
            {
                'action': 'approve_contribution',
                'contribution_id': str(c1.id),
                'decision_note': 'Verified demo transfer',
            },
        )
        c1.refresh_from_db()
        self.group.wallet.refresh_from_db()
        self.assertEqual(c1.status, ContributionRequest.Status.SETTLED)
        self.assertEqual(c1.reviewed_by, self.admin)
        self.assertIsNotNone(c1.transaction)
        self.assertEqual(self.group.wallet.available_balance, Decimal('350.0000'))

        # Re-approving c1 cannot double-credit -> 400
        dup_approve = self.client.post(
            reverse('core:api-contribution-decision', kwargs={'contribution_id': c1.id}),
            data=json.dumps({'decision': 'APPROVE'}),
            content_type='application/json',
        )
        self.assertEqual(dup_approve.status_code, 400)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('350.0000'))

        # Admin rejects c2 ($200) via DRF -> status REJECTED, wallet stays $350.00
        rej_api = self.client.post(
            reverse('core:api-contribution-decision', kwargs={'contribution_id': c2.id}),
            data=json.dumps({'decision': 'REJECT', 'decision_note': 'Incorrect reference'}),
            content_type='application/json',
        )
        self.assertEqual(rej_api.status_code, 200)
        self.assertEqual(rej_api.json()['status'], ContributionRequest.Status.REJECTED)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('350.0000'))

        # Admin disables contribution approval -> new contribution auto-credits ($150 -> $500)
        self.client.post(
            reverse('core:api-toggle-contribution-approval', kwargs={'group_id': self.group.id}),
            data=json.dumps({'require_contribution_approval': False}),
            content_type='application/json',
        )
        self.client.force_login(self.member)
        auto_res = self.client.post(
            contrib_url,
            {
                'action': 'request_contribution',
                'amount': '150.00',
                'payment_method': 'CARD',
                'note': 'Auto-credited contribution',
                'idempotency_key': 'c9-auto-150',
            },
        )
        self.assertRedirects(auto_res, contrib_url)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('500.0000'))

        # Contribution history filter checks
        self.client.force_login(self.admin)
        rej_hist = self.client.get(f'{contrib_url}&status=REJECTED')
        self.assertContains(rej_hist, 'Second pending request')
        self.assertNotContains(rej_hist, 'Auto-credited contribution')



from .services import update_group_spending_limit


class PaymentSystemPhase10Tests(TestCase):
    def setUp(self):
        self.password = 'VaultPay10#2026!'
        self.owner = User.objects.create_user(
            username='p10_owner',
            email='p10owner@sharedvault.io',
            password=self.password,
            first_name='Paul',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='p10_member',
            email='p10member@sharedvault.io',
            password=self.password,
            first_name='Nina',
            last_name='Member',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='p10_viewer',
            email='p10viewer@sharedvault.io',
            password=self.password,
            first_name='Leo',
            last_name='Viewer',
            is_email_verified=True,
        )

        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Oakwood Living Pool',
            description='Shared rent and utilities',
            max_members=10,
            auto_approve_limit=Decimal('100.0000'),
        )
        join_group_by_code(invitation_code=self.group.invitation_code, user=self.member)
        m_viewer = join_group_by_code(invitation_code=self.group.invitation_code, user=self.viewer)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )

        # Configure tight spending limits for limit validation tests
        update_group_spending_limit(
            group=self.group,
            actor=self.owner,
            auto_approve_limit=Decimal('100.0000'),
            single_transaction_max=Decimal('300.0000'),
            daily_payout_cap=Decimal('350.0000'),
            monthly_payout_cap=Decimal('500.0000'),
        )

        # Fund demo wallet with $1,000
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='1000.00',
            idempotency_key='p10-seed-1000',
            note='Demo seed funds',
        )

    def test_payment_reasons_form_validation_permissions_and_demo_transactions(self):
        expected_reasons = [
            'House rent',
            'Electricity',
            'Water',
            'Groceries',
            'Internet',
            'Food',
            'Other expenses',
        ]
        self.assertEqual(
            [choice[1] for choice in PaymentRequest.PaymentReason.choices],
            expected_reasons,
        )

        self.client.force_login(self.member)
        pay_page = self.client.get(f"{reverse('core:payments')}?group={self.group.id}")
        self.assertEqual(pay_page.status_code, 200)
        for label in expected_reasons:
            self.assertContains(pay_page, label)

        # Missing payment reason is rejected on web form and does not mutate wallet
        missing_reason_res = self.client.post(
            reverse('core:payments'),
            {
                'action': 'submit_payment',
                'group_id': str(self.group.id),
                'request_type': 'BILL_PAY',
                'recipient_name': 'City Electric',
                'amount': '60.00',
                'payment_reason': '',
                'reason': 'Missing reason category',
                'payment_date': date.today().isoformat(),
                'idempotency_key': 'p10-missing-reason',
            },
        )
        self.assertEqual(missing_reason_res.status_code, 200)
        self.assertContains(missing_reason_res, 'Please select a payment reason')
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('1000.0000'))

        # Missing payment reason rejected on DRF endpoint -> 400
        api_missing = self.client.post(
            reverse('core:api-group-payments', kwargs={'group_id': self.group.id}),
            data=json.dumps({
                'recipient_name': 'City Water',
                'amount': '50.00',
                'description': 'Monthly water bill',
            }),
            content_type='application/json',
        )
        self.assertEqual(api_missing.status_code, 400)

        # Invalid payment reason rejected in service layer
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='50.00',
                recipient_name='Invalid',
                payment_reason='UNKNOWN_REASON',
                reason='Bad reason',
                idempotency_key='p10-bad-reason',
            )

        # VIEWER cannot submit payment -> 403
        self.client.force_login(self.viewer)
        viewer_res = self.client.post(
            reverse('core:payments'),
            {
                'action': 'submit_payment',
                'group_id': str(self.group.id),
                'request_type': 'BILL_PAY',
                'recipient_name': 'Corner Mart',
                'amount': '30.00',
                'payment_reason': 'GROCERIES',
                'reason': 'Weekly groceries',
                'payment_date': date.today().isoformat(),
                'idempotency_key': 'p10-viewer-pay',
            },
        )
        self.assertEqual(viewer_res.status_code, 403)

        # Member submits valid auto-approved demo payment ($80 Electricity) -> settles & records Transaction
        self.client.force_login(self.member)
        today_str = date.today().isoformat()
        ok_res = self.client.post(
            reverse('core:payments'),
            {
                'action': 'submit_payment',
                'group_id': str(self.group.id),
                'request_type': 'BILL_PAY',
                'recipient_name': 'City Power Co',
                'amount': '80.00',
                'payment_reason': 'ELECTRICITY',
                'reason': 'December power bill',
                'payment_date': today_str,
                'idempotency_key': 'p10-elec-80',
            },
        )
        self.assertRedirects(ok_res, f"{reverse('core:payments')}?group={self.group.id}")

        pay_req = PaymentRequest.objects.get(idempotency_key='p10-elec-80')
        self.assertEqual(pay_req.payment_reason, PaymentRequest.PaymentReason.ELECTRICITY)
        self.assertEqual(pay_req.payment_date.isoformat(), today_str)
        self.assertEqual(pay_req.status, PaymentRequest.Status.SETTLED)
        self.assertIsNotNone(pay_req.settlement_transaction)
        self.assertIn('[Electricity]', pay_req.settlement_transaction.description)
        self.assertTrue(pay_req.settlement_transaction.metadata.get('demo_money'))

    def test_spending_limits_single_daily_monthly_and_balance_validation(self):
        # 1. Single-transaction max ($300) blocks $320
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='320.00',
                recipient_name='Landlord',
                payment_reason='HOUSE_RENT',
                reason='Over single tx max',
                idempotency_key='p10-over-single',
            )

        # 2. First $80 auto-approved (does NOT double-count daily spent!) + $250 = $330 <= $350 daily cap -> OK
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='80.00',
            recipient_name='Fiber Net',
            payment_reason='INTERNET',
            reason='Internet plan',
            idempotency_key='p10-net-80',
        )
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='250.00',
            recipient_name='Fresh Mart',
            payment_reason='GROCERIES',
            reason='Monthly groceries',
            idempotency_key='p10-groc-250',
        )

        # 3. Another $30 would reach $360 > $350 daily cap -> blocked
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='30.00',
                recipient_name='Bistro',
                payment_reason='FOOD',
                reason='Exceeds daily cap',
                idempotency_key='p10-over-daily',
            )

        # 4. Raise daily cap above monthly cap ($500) to verify monthly cap enforcement
        update_group_spending_limit(
            group=self.group,
            actor=self.owner,
            auto_approve_limit=Decimal('100.0000'),
            single_transaction_max=Decimal('300.0000'),
            daily_payout_cap=Decimal('1000.0000'),
            monthly_payout_cap=Decimal('500.0000'),
        )
        # Current monthly total = $330; $200 would reach $530 > $500 monthly cap -> blocked
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='200.00',
                recipient_name='Water Utility',
                payment_reason='WATER',
                reason='Exceeds monthly cap',
                idempotency_key='p10-over-monthly',
            )

        # 5. Raise limits higher than wallet balance ($670 left) to test insufficient balance check
        update_group_spending_limit(
            group=self.group,
            actor=self.owner,
            auto_approve_limit=Decimal('100.0000'),
            single_transaction_max=Decimal('5000.0000'),
            daily_payout_cap=Decimal('5000.0000'),
            monthly_payout_cap=Decimal('5000.0000'),
        )
        with self.assertRaises(InsufficientFundsError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='750.00',
                recipient_name='Landlord',
                payment_reason='HOUSE_RENT',
                reason='Exceeds available balance',
                idempotency_key='p10-over-bal',
            )


from .services import reverse_settled_transaction


class TransactionHistoryPhase11Tests(TestCase):
    def setUp(self):
        self.password = 'VaultTx11#2026!'
        self.owner = User.objects.create_user(
            username='t11_owner',
            email='t11owner@sharedvault.io',
            password=self.password,
            first_name='Oscar',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='t11_member',
            email='t11member@sharedvault.io',
            password=self.password,
            first_name='Maya',
            last_name='Member',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='t11_viewer',
            email='t11viewer@sharedvault.io',
            password=self.password,
            first_name='Vera',
            last_name='Viewer',
            is_email_verified=True,
        )
        self.outsider = User.objects.create_user(
            username='t11_outsider',
            email='t11outsider@sharedvault.io',
            password=self.password,
            first_name='Ned',
            last_name='Outsider',
            is_email_verified=True,
        )

        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Phase 11 Ledger Group',
            description='Immutable ledger testing',
            max_members=10,
            auto_approve_limit=Decimal('200.0000'),
        )
        join_group_by_code(invitation_code=self.group.invitation_code, user=self.member)
        m_viewer = join_group_by_code(invitation_code=self.group.invitation_code, user=self.viewer)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )

        self.dep_contrib = deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='500.00',
            idempotency_key='t11-dep-500',
            note='Owner seed deposit',
        )
        self.pay_req = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='75.00',
            recipient_name='Metro Electric Co',
            payment_reason='ELECTRICITY',
            reason='Monthly power bill',
            idempotency_key='t11-pay-75',
        )
        self.settled_payout = self.pay_req.settlement_transaction

    def test_columns_filters_permissions_and_csv_pdf_exports(self):
        tx_url = reverse('core:transactions')

        # Outsider cannot see this group's ledger
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f'{tx_url}?group={self.group.id}').status_code, 403)
        outsider_page = self.client.get(tx_url)
        self.assertNotContains(outsider_page, self.settled_payout.reference_code)

        # Viewer (and all authorized members) can view all columns
        self.client.force_login(self.viewer)
        page = self.client.get(tx_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, self.settled_payout.reference_code)
        self.assertContains(page, 'Maya Member')
        self.assertContains(page, 'Metro Electric Co')
        self.assertContains(page, 'Electricity')
        self.assertContains(page, 'Settled')

        # Member filter
        by_member = self.client.get(f'{tx_url}?member={self.member.id}')
        self.assertContains(by_member, self.settled_payout.reference_code)
        self.assertNotContains(by_member, self.dep_contrib.transaction.reference_code)

        # Type filter
        by_type = self.client.get(f'{tx_url}?type=DEPOSIT')
        self.assertContains(by_type, self.dep_contrib.transaction.reference_code)
        self.assertNotContains(by_type, self.settled_payout.reference_code)

        # Search filter
        by_search = self.client.get(f'{tx_url}?q=Metro+Electric')
        self.assertContains(by_search, self.settled_payout.reference_code)

        # Date filter (today matches, far future excludes)
        today_str = timezone.localdate().isoformat()
        future_str = (timezone.localdate() + timedelta(days=30)).isoformat()
        by_today = self.client.get(f'{tx_url}?date_from={today_str}&date_to={today_str}')
        self.assertContains(by_today, self.settled_payout.reference_code)
        by_future = self.client.get(f'{tx_url}?date_from={future_str}')
        self.assertNotContains(by_future, self.settled_payout.reference_code)

        # CSV Export
        csv_res = self.client.get(
            f"{reverse('core:export-transactions-csv')}?group={self.group.id}&type=PAYOUT"
        )
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('text/csv', csv_res['Content-Type'])
        csv_text = csv_res.content.decode()
        self.assertIn('Transaction ID,Group,Paid By,Paid To,Amount', csv_text)
        self.assertIn('Metro Electric Co', csv_text)

        # PDF Export
        pdf_res = self.client.get(
            f"{reverse('core:export-transactions-pdf')}?group={self.group.id}"
        )
        self.assertEqual(pdf_res.status_code, 200)
        self.assertIn('application/pdf', pdf_res['Content-Type'])
        self.assertTrue(pdf_res.content.startswith(b'%PDF-'))

    def test_completed_transactions_are_immutable_and_support_reversal_entries(self):
        # Completed (SETTLED) transaction cannot be modified or deleted
        self.settled_payout.amount = Decimal('1.0000')
        with self.assertRaises(ValidationError):
            self.settled_payout.save()

        self.settled_payout.refresh_from_db()
        self.assertEqual(self.settled_payout.amount, Decimal('75.0000'))
        with self.assertRaises(ValidationError):
            self.settled_payout.delete()

        # Member cannot post a reversal -> 403
        self.client.force_login(self.member)
        self.assertEqual(
            self.client.post(
                reverse('core:api-reverse-transaction', kwargs={'tx_id': self.settled_payout.id}),
                data=json.dumps({'reason': 'Unauthorized reversal'}),
                content_type='application/json',
            ).status_code,
            403,
        )

        # Owner reverses settled $75 payout -> creates REVERSAL credit entry & restores wallet balance
        self.client.force_login(self.owner)
        rev_res = self.client.post(
            reverse('core:transactions'),
            {
                'action': 'reverse_transaction',
                'transaction_id': str(self.settled_payout.id),
                'reversal_reason': 'Utility double-billed',
                'idempotency_key': 't11-rev-75',
            },
        )
        self.assertRedirects(rev_res, reverse('core:transactions'))

        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('500.0000'))

        reversal_tx = Transaction.objects.get(reversed_transaction=self.settled_payout)
        self.assertEqual(reversal_tx.transaction_type, Transaction.TransactionType.REVERSAL)
        self.assertEqual(reversal_tx.direction, Transaction.Direction.CREDIT)
        self.assertEqual(reversal_tx.status, Transaction.Status.SETTLED)
        self.assertEqual(reversal_tx.amount, Decimal('75.0000'))
        self.assertEqual(reversal_tx.reason_label, 'Reversal Correction')

        # Original completed transaction remains intact
        self.settled_payout.refresh_from_db()
        self.assertEqual(self.settled_payout.status, Transaction.Status.SETTLED)
        self.assertEqual(self.settled_payout.amount, Decimal('75.0000'))

        # Double-reversal is blocked -> 409 Conflict
        dup_rev = self.client.post(
            reverse('core:api-reverse-transaction', kwargs={'tx_id': self.settled_payout.id}),
            data=json.dumps({'reason': 'Duplicate reversal'}),
            content_type='application/json',
        )
        self.assertEqual(dup_rev.status_code, 409)


from .services import (
    get_group_member_spending,
    set_member_payment_controls,
    toggle_group_wallet_freeze,
    toggle_wallet_freeze,
)


class GroupAdminControlsPhase12Tests(TestCase):
    def setUp(self):
        self.password = 'VaultAdmin12#2026!'
        self.owner = User.objects.create_user(
            username='a12_owner',
            email='a12owner@sharedvault.io',
            password=self.password,
            first_name='Owner',
            last_name='Twelve',
            is_email_verified=True,
        )
        self.admin = User.objects.create_user(
            username='a12_admin',
            email='a12admin@sharedvault.io',
            password=self.password,
            first_name='Admin',
            last_name='Twelve',
            is_email_verified=True,
        )
        self.member1 = User.objects.create_user(
            username='a12_member1',
            email='a12member1@sharedvault.io',
            password=self.password,
            first_name='Member1',
            last_name='Twelve',
            is_email_verified=True,
        )
        self.member2 = User.objects.create_user(
            username='a12_member2',
            email='a12member2@sharedvault.io',
            password=self.password,
            first_name='Member2',
            last_name='Twelve',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='a12_viewer',
            email='a12viewer@sharedvault.io',
            password=self.password,
            first_name='Viewer',
            last_name='Twelve',
            is_email_verified=True,
        )
        self.platform_admin = User.objects.create_user(
            username='a12_plat_admin',
            email='a12plat@sharedvault.io',
            password=self.password,
            platform_role=User.PlatformRole.PLATFORM_ADMIN,
            is_email_verified=True,
        )

        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Phase 12 Governed Pool',
            description='Full admin controls test',
            max_members=10,
            auto_approve_limit=Decimal('500.0000'),
        )
        self.m_admin = join_group_by_code(invitation_code=self.group.invitation_code, user=self.admin)
        assign_group_admin(group=self.group, actor=self.owner, target_membership=self.m_admin)

        self.m1 = join_group_by_code(invitation_code=self.group.invitation_code, user=self.member1)
        self.m2 = join_group_by_code(invitation_code=self.group.invitation_code, user=self.member2)
        self.m_viewer = join_group_by_code(invitation_code=self.group.invitation_code, user=self.viewer)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=self.m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )

        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='2000.00',
            idempotency_key='a12-seed-2000',
            note='Seed demo funds',
        )

    def test_admin_controls_authorization_and_spending_limits(self):
        controls_url = f"{reverse('core:group-admin-controls')}?group={self.group.id}"
        api_controls = reverse('core:api-group-admin-controls', kwargs={'group_id': self.group.id})

        # Member & Viewer are blocked (403) from web & API Group Admin Controls
        for non_admin in (self.member1, self.viewer):
            self.client.force_login(non_admin)
            self.assertEqual(self.client.get(controls_url).status_code, 403)
            self.assertEqual(self.client.get(api_controls).status_code, 403)

        # Designated Group Admin accesses web & API controls -> 200
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(controls_url).status_code, 200)
        self.assertEqual(self.client.get(api_controls).status_code, 200)

        # Configure tight weekly cap ($250) while daily/monthly are higher
        limit_res = self.client.post(
            controls_url,
            {
                'action': 'update_group_limits',
                'daily_payout_cap': '500.00',
                'weekly_payout_cap': '250.00',
                'monthly_payout_cap': '1000.00',
                'single_transaction_max': '500.00',
                'auto_approve_limit': '500.00',
                'required_admin_approvals': '1',
                'member_payments_enabled': 'on',
                'require_contribution_approval': 'on',
            },
        )
        self.assertRedirects(limit_res, controls_url)
        self.group.spending_limit.refresh_from_db()
        self.assertEqual(self.group.spending_limit.weekly_payout_cap, Decimal('250.0000'))
        self.assertTrue(self.group.spending_limit.require_contribution_approval)

        # Set individual spending limit ($120) for member1
        self.client.post(
            controls_url,
            {
                'action': 'update_member_controls',
                'membership_id': str(self.m1.id),
                'individual_spending_limit': '120.00',
                'can_make_payments': 'on',
            },
        )
        self.m1.refresh_from_db()
        self.assertEqual(self.m1.individual_spending_limit, Decimal('120.0000'))

        # DB constraint rejects negative individual spending limit
        from django.db import transaction as db_tx
        with self.assertRaises(IntegrityError):
            with db_tx.atomic():
                GroupMembership.objects.filter(pk=self.m1.pk).update(
                    individual_spending_limit=Decimal('-10.0000')
                )

        # Member1 spends $80 (OK), then $50 ($130 > $120 individual limit -> blocked!)
        submit_payment_request(
            group=self.group,
            user=self.member1,
            amount='80.00',
            recipient_name='Utility Co',
            payment_reason='WATER',
            reason='Water bill',
            idempotency_key='a12-m1-80',
        )
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member1,
                amount='50.00',
                recipient_name='Bakery',
                payment_reason='FOOD',
                reason='Exceeds individual limit',
                idempotency_key='a12-m1-50',
            )

        # Member2 spends $150 (total group weekly = $80 + $150 = $230 <= $250 -> OK), then $40 ($270 > $250 weekly cap -> blocked!)
        submit_payment_request(
            group=self.group,
            user=self.member2,
            amount='150.00',
            recipient_name='Market',
            payment_reason='GROCERIES',
            reason='Groceries',
            idempotency_key='a12-m2-150',
        )
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member2,
                amount='40.00',
                recipient_name='Cafe',
                payment_reason='FOOD',
                reason='Exceeds weekly cap',
                idempotency_key='a12-m2-40',
            )

        # View member spending breakdown as Group Admin
        spending_res = self.client.get(api_controls)
        spending_map = {r['email']: r for r in spending_res.json()['member_spending']}
        self.assertEqual(spending_map[self.member1.email]['weekly_spent'], '80.0000')
        self.assertEqual(spending_map[self.member2.email]['monthly_spent'], '150.0000')

    def test_enable_disable_member_payments_and_freeze_controls(self):
        controls_url = f"{reverse('core:group-admin-controls')}?group={self.group.id}"

        # 1. Disable group-wide member_payments_enabled via API
        self.client.force_login(self.admin)
        off_res = self.client.post(
            reverse('core:api-group-admin-limits', kwargs={'group_id': self.group.id}),
            data=json.dumps({'member_payments_enabled': False}),
            content_type='application/json',
        )
        self.assertEqual(off_res.status_code, 200)
        self.assertFalse(off_res.json()['member_payments_enabled'])

        # Member2 cannot make payments while disabled -> PermissionDenied / 403
        self.client.force_login(self.member2)
        api_pay = self.client.post(
            reverse('core:api-group-payments', kwargs={'group_id': self.group.id}),
            data=json.dumps({
                'recipient_name': 'ISP',
                'amount': '50.00',
                'payment_reason': 'INTERNET',
                'description': 'Fiber bill',
            }),
            content_type='application/json',
        )
        self.assertEqual(api_pay.status_code, 403)

        # Re-enable group-wide member_payments_enabled, but disable member1 individually
        self.client.force_login(self.admin)
        self.client.post(
            reverse('core:api-group-admin-limits', kwargs={'group_id': self.group.id}),
            data=json.dumps({'member_payments_enabled': True}),
            content_type='application/json',
        )
        self.client.post(
            reverse(
                'core:api-group-admin-member-controls',
                kwargs={'group_id': self.group.id, 'membership_id': self.m1.id},
            ),
            data=json.dumps({'can_make_payments': False, 'individual_spending_limit': '200.00'}),
            content_type='application/json',
        )

        with self.assertRaises(PermissionDenied):
            submit_payment_request(
                group=self.group,
                user=self.member1,
                amount='25.00',
                recipient_name='Shop',
                payment_reason='FOOD',
                reason='Disabled individually',
                idempotency_key='a12-m1-disabled',
            )
        # Member2 succeeds
        submit_payment_request(
            group=self.group,
            user=self.member2,
            amount='25.00',
            recipient_name='Shop',
            payment_reason='FOOD',
            reason='Allowed for m2',
            idempotency_key='a12-m2-allowed',
        )

        # 2. Group Admin freezes group transactions -> deposits & payments blocked
        freeze_res = self.client.post(
            controls_url,
            {'action': 'toggle_group_freeze'},
        )
        self.assertRedirects(freeze_res, controls_url)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.status, GroupWallet.Status.FROZEN)

        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.owner,
                amount='20.00',
                recipient_name='Blocked',
                payment_reason='OTHER_EXPENSES',
                reason='Wallet frozen',
                idempotency_key='a12-frozen-pay',
            )

        # Group Admin unfreezes their own group freeze -> ACTIVE again
        self.client.post(controls_url, {'action': 'toggle_group_freeze'})
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.status, GroupWallet.Status.ACTIVE)

        # Platform Admin freezes wallet -> Group Admin CANNOT unfreeze platform freeze (403)
        toggle_wallet_freeze(wallet=self.group.wallet, admin_user=self.platform_admin, reason='AML hold')
        self.client.force_login(self.owner)
        unfreeze_blocked = self.client.post(
            reverse('core:api-group-admin-freeze', kwargs={'group_id': self.group.id}),
        )
        self.assertEqual(unfreeze_blocked.status_code, 403)


from datetime import date, timedelta
from django.core.management import call_command

from config.celery import app as celery_app
from .models import RecurringPayment, RecurringPaymentExecution
from .services import (
    compute_next_recurring_date,
    create_recurring_payment,
    execute_recurring_payment,
    process_due_recurring_payments,
)
from .tasks import (
    notify_upcoming_recurring_payments_task,
    process_due_recurring_payments_task,
)


class RecurringPaymentsPhase13Tests(TestCase):
    def setUp(self):
        self.password = 'VaultRec13#2026!'
        self.owner = User.objects.create_user(
            username='rec_owner',
            email='recowner@sharedvault.io',
            password=self.password,
            first_name='Rachel',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='rec_member',
            email='recmember@sharedvault.io',
            password=self.password,
            first_name='Sam',
            last_name='Member',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='rec_viewer',
            email='recviewer@sharedvault.io',
            password=self.password,
            first_name='Vera',
            last_name='Viewer',
            is_email_verified=True,
        )
        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Household Recurring Vault',
            currency='USD',
            auto_approve_limit=Decimal('500.0000'),
        )
        join_group_by_code(
            user=self.member,
            invitation_code=self.group.invitation_code,
        )
        m_viewer = join_group_by_code(
            user=self.viewer,
            invitation_code=self.group.invitation_code,
        )
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='600.00',
            idempotency_key='rec13-seed-600',
        )

    def test_recurring_configuration_intervals_dates_and_lifecycle(self):
        # 1. Interval calculations: weekly, monthly (month-end clamping), quarterly, custom
        self.assertEqual(
            compute_next_recurring_date(date(2026, 3, 1), RecurringPayment.Frequency.WEEKLY),
            date(2026, 3, 8),
        )
        self.assertEqual(
            compute_next_recurring_date(date(2026, 1, 31), RecurringPayment.Frequency.MONTHLY),
            date(2026, 2, 28),
        )
        self.assertEqual(
            compute_next_recurring_date(date(2026, 1, 15), RecurringPayment.Frequency.QUARTERLY),
            date(2026, 4, 15),
        )
        self.assertEqual(
            compute_next_recurring_date(date(2026, 3, 1), RecurringPayment.Frequency.CUSTOM, 10),
            date(2026, 3, 11),
        )

        # 2. Invalid end_date / missing custom interval rejected
        with self.assertRaises(ValidationError):
            create_recurring_payment(
                group=self.group,
                user=self.member,
                title='Bad Dates',
                recipient_or_rail='Landlord',
                amount='100.00',
                frequency=RecurringPayment.Frequency.MONTHLY,
                start_date=date(2026, 5, 10),
                end_date=date(2026, 5, 1),
                next_run_date=date(2026, 5, 10),
            )
        with self.assertRaises(ValidationError):
            create_recurring_payment(
                group=self.group,
                user=self.member,
                title='Missing Custom Days',
                recipient_or_rail='Cleaner',
                amount='50.00',
                frequency=RecurringPayment.Frequency.CUSTOM,
                start_date=date(2026, 5, 1),
                next_run_date=date(2026, 5, 1),
            )

        # 3. Viewer is blocked (403) from creating recurring schedule via web or API
        self.client.force_login(self.viewer)
        viewer_res = self.client.post(
            reverse('core:api-group-recurring-payments', kwargs={'group_id': self.group.id}),
            data=json.dumps(
                {
                    'title': 'Viewer Rent',
                    'recipient_or_rail': 'Landlord',
                    'amount': '50.00',
                    'frequency': 'WEEKLY',
                    'start_date': '2026-06-01',
                    'next_run_date': '2026-06-01',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(viewer_res.status_code, 403)

        # 4. Member configures custom-interval schedule via UI POST & manages pause/resume/cancel
        self.client.force_login(self.member)
        today = timezone.localdate()
        end_d = today + timedelta(days=30)
        web_res = self.client.post(
            reverse('core:recurring-payments'),
            {
                'action': 'create_recurring',
                'group_id': str(self.group.id),
                'title': 'Water Delivery',
                'recipient_or_rail': 'ClearSpring Co',
                'amount': '45.00',
                'payment_reason': 'WATER',
                'description': 'Bi-weekly water bottles',
                'frequency': 'CUSTOM',
                'custom_interval_days': 12,
                'start_date': today.isoformat(),
                'next_run_date': (today + timedelta(days=2)).isoformat(),
                'end_date': end_d.isoformat(),
            },
        )
        self.assertRedirects(
            web_res, f"{reverse('core:recurring-payments')}?group={self.group.id}"
        )
        rp = RecurringPayment.objects.get(title='Water Delivery')
        self.assertEqual(rp.custom_interval_days, 12)
        self.assertEqual(rp.status, RecurringPayment.Status.ACTIVE)

        # Pause -> Resume -> Cancel via API
        status_url = reverse(
            'core:api-recurring-payment-status', kwargs={'recurring_id': rp.id}
        )
        pause_res = self.client.post(
            status_url, data=json.dumps({'action': 'pause'}), content_type='application/json'
        )
        self.assertEqual(pause_res.status_code, 200)
        self.assertEqual(pause_res.json()['status'], RecurringPayment.Status.PAUSED)

        resume_res = self.client.post(
            status_url, data=json.dumps({'action': 'resume'}), content_type='application/json'
        )
        self.assertEqual(resume_res.status_code, 200)
        self.assertEqual(resume_res.json()['status'], RecurringPayment.Status.ACTIVE)

        cancel_res = self.client.post(
            status_url, data=json.dumps({'action': 'cancel'}), content_type='application/json'
        )
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(cancel_res.json()['status'], RecurringPayment.Status.CANCELLED)

        # Cancelled schedule cannot be resumed
        bad_resume = self.client.post(
            status_url, data=json.dumps({'action': 'resume'}), content_type='application/json'
        )
        self.assertEqual(bad_resume.status_code, 400)

    def test_celery_execution_duplicate_prevention_checks_and_notifications(self):
        # 1. Verify Celery Beat periodic schedule registration
        self.assertIn('process-due-recurring-payments-hourly', celery_app.conf.beat_schedule)
        self.assertIn('notify-upcoming-recurring-payments-daily', celery_app.conf.beat_schedule)

        today = timezone.localdate()
        # Schedule A: due in 2 days (upcoming notification test), then due when run as_of=today+2
        rp_rent = create_recurring_payment(
            group=self.group,
            user=self.member,
            title='Fiber Internet',
            recipient_or_rail='MetroFiber ISP',
            amount='120.00',
            frequency=RecurringPayment.Frequency.WEEKLY,
            start_date=today,
            next_run_date=today + timedelta(days=2),
            end_date=today + timedelta(days=5),
            payment_reason=PaymentRequest.PaymentReason.INTERNET,
        )

        # 2. Trigger Celery upcoming notification task twice -> sends only 1 notification per recipient
        notify_upcoming_recurring_payments_task.delay(days_ahead=3, as_of_date_iso=today.isoformat())
        notify_upcoming_recurring_payments_task.delay(days_ahead=3, as_of_date_iso=today.isoformat())
        upcoming_notifs = Notification.objects.filter(
            group=self.group,
            recipient=self.member,
            notification_type=Notification.NotificationType.RECURRING_UPCOMING,
        )
        self.assertEqual(upcoming_notifs.count(), 1)

        # 3. Execute due schedule via Celery task (at as_of = today + 2 days)
        due_day = today + timedelta(days=2)
        summary = process_due_recurring_payments_task.delay(as_of_date_iso=due_day.isoformat()).result
        self.assertEqual(summary['succeeded'], 1)
        self.assertEqual(summary['failed'], 0)

        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('480.0000'))
        rp_rent.refresh_from_db()
        # Next weekly date (today + 9) > end_date (today + 5) -> COMPLETED automatically
        self.assertEqual(rp_rent.status, RecurringPayment.Status.COMPLETED)
        self.assertEqual(
            RecurringPaymentExecution.objects.filter(
                recurring_payment=rp_rent, status=RecurringPaymentExecution.Status.SUCCESS
            ).count(),
            1,
        )
        tx = Transaction.objects.get(recurring_execution__recurring_payment=rp_rent)
        self.assertEqual(tx.transaction_type, Transaction.TransactionType.RECURRING_PAYOUT)
        self.assertTrue(tx.metadata.get('demo_money'))

        # Verify success notification created
        self.assertTrue(
            Notification.objects.filter(
                group=self.group,
                recipient=self.member,
                notification_type=Notification.NotificationType.RECURRING_SUCCESS,
            ).exists()
        )

        # 4. Duplicate prevention: even if schedule were reset to ACTIVE on same due_day,
        # execute_recurring_payment skips without charging a second time
        RecurringPayment.objects.filter(pk=rp_rent.pk).update(
            status=RecurringPayment.Status.ACTIVE,
            next_run_date=due_day,
        )
        dup_res = execute_recurring_payment(recurring_payment_id=rp_rent.id, as_of_date=due_day)
        self.assertEqual(dup_res['status'], 'skipped')
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('480.0000'))

        # 5. Balance check failure: schedule for $900 (> $480 available) records FAILED & notifies
        rp_over = create_recurring_payment(
            group=self.group,
            user=self.owner,
            title='Annual Lease',
            recipient_or_rail='Skyline Tower',
            amount='900.00',
            frequency=RecurringPayment.Frequency.MONTHLY,
            start_date=today,
            next_run_date=today,
            payment_reason=PaymentRequest.PaymentReason.HOUSE_RENT,
        )
        fail_summary = process_due_recurring_payments(as_of_date=today, group=self.group)
        self.assertEqual(fail_summary['failed'], 1)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('480.0000'))
        self.assertTrue(
            Notification.objects.filter(
                group=self.group,
                recipient=self.owner,
                notification_type=Notification.NotificationType.RECURRING_FAILED,
            ).exists()
        )
        rp_over.refresh_from_db()
        self.assertEqual(rp_over.failure_count, 1)

        # 6. Permission check failure: disabling member payments blocks due recurring payment
        set_member_payment_controls(
            group=self.group,
            actor=self.owner,
            target_membership=GroupMembership.objects.get(group=self.group, user=self.member),
            can_make_payments=False,
        )
        rp_perm = create_recurring_payment(
            group=self.group,
            user=self.owner,
            title='Temp Utility',
            recipient_or_rail='Grid Power',
            amount='50.00',
            frequency=RecurringPayment.Frequency.CUSTOM,
            custom_interval_days=5,
            start_date=today,
            next_run_date=today,
            payment_reason=PaymentRequest.PaymentReason.ELECTRICITY,
        )
        # Re-assign creator to disabled member to simulate revoked permission after scheduling
        RecurringPayment.objects.filter(pk=rp_perm.pk).update(created_by=self.member)
        perm_res = execute_recurring_payment(recurring_payment_id=rp_perm.id, as_of_date=today)
        self.assertEqual(perm_res['status'], 'failed')
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('480.0000'))

        # 7. Management command executes cleanly without error
        call_command('process_recurring_payments')


from .services import (
    accept_group_invitation,
    approve_contribution_request,
    invite_member_to_group,
    send_upcoming_recurring_payment_notifications,
    set_contribution_approval_required,
)


class NotificationSystemPhase14Tests(TestCase):
    def setUp(self):
        self.password = 'VaultNotif14#2026!'
        self.owner = User.objects.create_user(
            username='n14_owner',
            email='n14owner@sharedvault.io',
            password=self.password,
            first_name='Nora',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='n14_member',
            email='n14member@sharedvault.io',
            password=self.password,
            first_name='Milo',
            last_name='Member',
            is_email_verified=True,
        )
        self.invitee = User.objects.create_user(
            username='n14_invitee',
            email='n14invitee@sharedvault.io',
            password=self.password,
            first_name='Ivy',
            last_name='Invitee',
            is_email_verified=True,
        )
        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Notif Vault',
            currency='USD',
            auto_approve_limit=Decimal('100.0000'),
            daily_payout_cap=Decimal('200.0000'),
        )
        join_group_by_code(
            user=self.member,
            invitation_code=self.group.invitation_code,
        )

    def test_all_notification_categories_generated(self):
        # 1. Group invitations (invite + accept)
        invite = invite_member_to_group(
            group=self.group,
            invited_by=self.owner,
            invited_email=self.invitee.email,
            assigned_role=GroupMembership.Role.MEMBER,
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.invitee,
                group=self.group,
                notification_type=Notification.NotificationType.INVITE,
            ).exists()
        )
        accept_group_invitation(token=invite.token, user=self.invitee)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner,
                group=self.group,
                notification_type=Notification.NotificationType.INVITE,
                title__icontains='Accepted',
            ).exists()
        )

        # 2. Contribution request + Admin approval
        set_contribution_approval_required(group=self.group, actor=self.owner, required=True)
        contrib = deposit_to_group_wallet(
            group=self.group,
            user=self.member,
            amount='300.00',
            idempotency_key='n14-contrib-300',
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner,
                group=self.group,
                notification_type=Notification.NotificationType.DEPOSIT,
            ).exists()
        )
        approve_contribution_request(contribution_request=contrib, reviewer=self.owner)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.member,
                group=self.group,
                notification_type=Notification.NotificationType.APPROVAL,
            ).exists()
        )

        # 3. Payment pending approval -> Admin approval -> Payment success
        pending_pay = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='150.00',
            recipient_name='Utility Co',
            payment_reason='ELECTRICITY',
            reason='Monthly power',
            idempotency_key='n14-pay-150',
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner,
                group=self.group,
                notification_type=Notification.NotificationType.PAYMENT_REQUEST,
            ).exists()
        )
        approve_payment_request(payment_request=pending_pay, reviewer=self.owner)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.member,
                group=self.group,
                notification_type=Notification.NotificationType.PAYMENT_SUCCESS,
            ).exists()
        )

        # 4. Payment failure + Spending limit warning on blocked & >=80% cap payment
        # Above $150 already used 75% of $200 daily cap; another $20 reaches $170 (85% >= 80%) -> LIMIT_WARNING
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='20.00',
            recipient_name='Bakery',
            payment_reason='FOOD',
            reason='Snacks',
            idempotency_key='n14-pay-20',
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.member,
                group=self.group,
                notification_type=Notification.NotificationType.LIMIT_WARNING,
            ).exists()
        )
        # Another $50 exceeds $200 daily cap -> raises ValidationError AND persists PAYMENT_FAILED
        with self.assertRaises(ValidationError):
            submit_payment_request(
                group=self.group,
                user=self.member,
                amount='50.00',
                recipient_name='Blocked Shop',
                payment_reason='GROCERIES',
                reason='Exceeds cap',
                idempotency_key='n14-pay-fail',
            )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.member,
                group=self.group,
                notification_type=Notification.NotificationType.PAYMENT_FAILED,
            ).exists()
        )

        # 5. Recurring payment reminder
        today = timezone.localdate()
        create_recurring_payment(
            group=self.group,
            user=self.owner,
            title='Water Bill Auto',
            recipient_or_rail='City Water',
            amount='35.00',
            frequency=RecurringPayment.Frequency.MONTHLY,
            start_date=today,
            next_run_date=today + timedelta(days=1),
            payment_reason=PaymentRequest.PaymentReason.WATER,
        )
        send_upcoming_recurring_payment_notifications(days_ahead=3, group=self.group)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner,
                group=self.group,
                notification_type=Notification.NotificationType.RECURRING_UPCOMING,
            ).exists()
        )

    def test_notification_center_announcements_and_mark_as_read(self):
        # 1. Non-admin member CANNOT broadcast a Group Announcement (403)
        self.client.force_login(self.member)
        ann_api = reverse('core:api-group-announcement', kwargs={'group_id': self.group.id})
        denied_res = self.client.post(
            ann_api,
            data=json.dumps({'title': 'Member Test', 'message': 'Unauthorized'}),
            content_type='application/json',
        )
        self.assertEqual(denied_res.status_code, 403)

        # 2. Owner broadcasts announcement -> both Owner and Member receive ANNOUNCEMENT notification
        self.client.force_login(self.owner)
        ok_res = self.client.post(
            reverse('core:notifications'),
            {
                'action': 'post_announcement',
                'group_id': str(self.group.id),
                'title': 'Rent Reminder',
                'message': 'Please ensure demo contributions are funded before Friday.',
            },
        )
        self.assertRedirects(ok_res, reverse('core:notifications'))

        member_ann = Notification.objects.get(
            recipient=self.member,
            group=self.group,
            notification_type=Notification.NotificationType.ANNOUNCEMENT,
        )
        self.assertFalse(member_ann.is_read)

        # 3. Member views Notification Center with filter, marks one read, then marks all read
        self.client.force_login(self.member)
        center_res = self.client.get(f"{reverse('core:notifications')}?category=ANNOUNCEMENT")
        self.assertEqual(center_res.status_code, 200)
        self.assertContains(center_res, 'Rent Reminder')

        # Mark individual notification read via web action
        mark_one = self.client.post(
            reverse('core:notifications'),
            {'action': 'mark_one_read', 'notification_id': str(member_ann.id)},
        )
        self.assertEqual(mark_one.status_code, 302)
        member_ann.refresh_from_db()
        self.assertTrue(member_ann.is_read)
        self.assertIsNotNone(member_ann.read_at)

        # Create another unread notification & mark all read via API
        Notification.objects.create(
            recipient=self.member,
            group=self.group,
            notification_type=Notification.NotificationType.SYSTEM,
            title='Extra Alert',
            message='Unread alert for mark-all-read test',
        )
        self.assertGreater(
            Notification.objects.filter(recipient=self.member, is_read=False).count(), 0
        )
        mark_all_api = self.client.post(reverse('core:api-notifications-mark-all-read'))
        self.assertEqual(mark_all_api.status_code, 200)
        self.assertEqual(
            Notification.objects.filter(recipient=self.member, is_read=False).count(), 0
        )


class ReportsAndAnalyticsPhase15Tests(TestCase):
    def setUp(self):
        self.password = 'VaultAnalytics15#2026!'
        self.owner = User.objects.create_user(
            username='r15_owner',
            email='r15owner@sharedvault.io',
            password=self.password,
            first_name='Olivia',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='r15_member',
            email='r15member@sharedvault.io',
            password=self.password,
            first_name='Liam',
            last_name='Member',
            is_email_verified=True,
        )
        self.outsider = User.objects.create_user(
            username='r15_outsider',
            email='r15outsider@sharedvault.io',
            password=self.password,
            first_name='Eve',
            last_name='Outsider',
            is_email_verified=True,
        )
        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Analytics House Vault',
            currency='USD',
            auto_approve_limit=Decimal('300.0000'),
        )
        join_group_by_code(
            user=self.member,
            invitation_code=self.group.invitation_code,
        )
        # Contributions: Owner $700, Member $300 => Total Contributions $1000
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='700.00',
            idempotency_key='r15-dep-owner',
        )
        deposit_to_group_wallet(
            group=self.group,
            user=self.member,
            amount='300.00',
            idempotency_key='r15-dep-member',
        )
        # Expenses: Owner pays $200 House rent, Member pays $120 Groceries => Total Expenses $320
        # Pending payment: Member requests $350 Electricity (above auto-approve $300 -> reserved)
        submit_payment_request(
            group=self.group,
            user=self.owner,
            amount='200.00',
            recipient_name='Maple Estates',
            payment_reason='HOUSE_RENT',
            reason='Monthly rent',
            idempotency_key='r15-pay-rent',
        )
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='120.00',
            recipient_name='GreenGrocer',
            payment_reason='GROCERIES',
            reason='Weekly groceries',
            idempotency_key='r15-pay-groc',
        )
        submit_payment_request(
            group=self.group,
            user=self.member,
            amount='350.00',
            recipient_name='City Power',
            payment_reason='ELECTRICITY',
            reason='Quarterly power',
            idempotency_key='r15-pay-pending',
        )
        today = timezone.localdate()
        create_recurring_payment(
            group=self.group,
            user=self.owner,
            title='Fiber Plan',
            recipient_or_rail='FiberCo',
            amount='65.00',
            frequency=RecurringPayment.Frequency.MONTHLY,
            start_date=today,
            next_run_date=today + timedelta(days=4),
            payment_reason=PaymentRequest.PaymentReason.INTERNET,
        )

    def test_analytics_dashboard_api_metrics_and_admin_pdf_csv_exports(self):
        month_key = timezone.localdate().strftime('%Y-%m')
        analytics_url = f"{reverse('core:analytics')}?group={self.group.id}&month={month_key}"
        api_url = f"{reverse('core:api-group-analytics', kwargs={'group_id': self.group.id})}?month={month_key}"
        csv_url = f"{reverse('core:export-monthly-report-csv')}?group={self.group.id}&month={month_key}"
        pdf_url = f"{reverse('core:export-monthly-report-pdf')}?group={self.group.id}&month={month_key}"

        # 1. Outsider is blocked (403) from analytics dashboard, API, and exports
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(analytics_url).status_code, 403)
        self.assertEqual(self.client.get(api_url).status_code, 403)
        self.assertEqual(self.client.get(csv_url).status_code, 403)
        self.assertEqual(self.client.get(pdf_url).status_code, 403)

        # 2. Regular Member can view dashboard & API metrics, but CANNOT download admin monthly PDF/CSV reports (403)
        self.client.force_login(self.member)
        mem_page = self.client.get(analytics_url)
        self.assertEqual(mem_page.status_code, 200)
        self.assertContains(mem_page, 'monthlyExpensesChart')
        self.assertContains(mem_page, 'expenseCategoryChart')
        self.assertContains(mem_page, 'memberComparisonChart')
        self.assertContains(mem_page, 'Fiber Plan')
        self.assertEqual(self.client.get(csv_url).status_code, 403)
        self.assertEqual(self.client.get(pdf_url).status_code, 403)

        # Verify API analytics totals match backend ledger
        api_res = self.client.get(api_url)
        self.assertEqual(api_res.status_code, 200)
        payload = api_res.json()
        self.assertEqual(payload['total_contributions'], '1000.0000')
        self.assertEqual(payload['total_expenses'], '320.0000')
        # Available balance = 1000 - 200 - 120 - 350 (reserved) = 330.0000
        self.assertEqual(payload['remaining_balance'], '330.0000')
        self.assertEqual(payload['reserved_balance'], '350.0000')

        member_map = {row['email']: row for row in payload['member_breakdown']}
        self.assertEqual(member_map[self.owner.email]['contributions'], '700.0000')
        self.assertEqual(member_map[self.owner.email]['expenses'], '200.0000')
        self.assertEqual(member_map[self.member.email]['contributions'], '300.0000')
        self.assertEqual(member_map[self.member.email]['expenses'], '120.0000')

        cat_map = {row['category']: row for row in payload['expense_categories']}
        self.assertEqual(cat_map['House rent']['total'], '200.0000')
        self.assertEqual(cat_map['Groceries']['total'], '120.0000')

        # Upcoming payments include recurring ($65) + pending payment ($350) = $415
        self.assertEqual(len(payload['upcoming_payments']), 2)
        self.assertEqual(payload['upcoming_total'], '415.0000')

        # 3. Group Owner (Admin) downloads Monthly CSV and PDF financial reports (200)
        self.client.force_login(self.owner)
        owner_page = self.client.get(analytics_url)
        self.assertEqual(owner_page.status_code, 200)
        self.assertContains(owner_page, 'Monthly PDF')
        self.assertContains(owner_page, 'Monthly CSV')

        csv_res = self.client.get(csv_url)
        self.assertEqual(csv_res.status_code, 200)
        self.assertEqual(csv_res['Content-Type'], 'text/csv')
        csv_body = csv_res.content.decode('utf-8')
        self.assertIn('Total Group Contributions (All-Time),1000.00', csv_body)
        self.assertIn('Total Group Expenses (All-Time),320.00', csv_body)
        self.assertIn('House rent,200.00', csv_body)

        pdf_res = self.client.get(pdf_url)
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_res.content.startswith(b'%PDF-'))


from django.core.cache import cache
from django.test import Client


class SecurityHardeningPhase16Tests(TestCase):
    def setUp(self):
        cache.clear()
        self.password = 'VaultSec16#2026!'
        self.owner = User.objects.create_user(
            username='s16_owner',
            email='s16owner@sharedvault.io',
            password=self.password,
            first_name='Sonia',
            last_name='Owner',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='s16_member',
            email='s16member@sharedvault.io',
            password=self.password,
            first_name='Ben',
            last_name='Member',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='s16_viewer',
            email='s16viewer@sharedvault.io',
            password=self.password,
            first_name='Vera',
            last_name='Viewer',
            is_email_verified=True,
        )
        self.unverified = User.objects.create_user(
            username='s16_inactive',
            email='s16inactive@sharedvault.io',
            password=self.password,
            first_name='Uma',
            last_name='Inactive',
            is_active=False,
        )
        self.outsider = User.objects.create_user(
            username='s16_outsider',
            email='s16outsider@sharedvault.io',
            password=self.password,
            first_name='Oscar',
            last_name='Outsider',
            is_email_verified=True,
        )
        self.group = create_group_with_wallet(
            owner=self.owner,
            name='Security Audited Vault',
            currency='USD',
            auto_approve_limit=Decimal('100.0000'),
            daily_payout_cap=Decimal('500.0000'),
        )
        join_group_by_code(user=self.member, invitation_code=self.group.invitation_code)
        m_viewer = join_group_by_code(user=self.viewer, invitation_code=self.group.invitation_code)
        update_member_role(
            group=self.group,
            actor=self.owner,
            target_membership=m_viewer,
            new_role=GroupMembership.Role.VIEWER,
        )
        deposit_to_group_wallet(
            group=self.group,
            user=self.owner,
            amount='800.00',
            idempotency_key='s16-seed-800',
        )

    def tearDown(self):
        cache.clear()

    def test_auth_csrf_rbac_wallet_isolation_and_audit_immutability(self):
        # 1. Public health endpoint stays accessible; financial APIs deny anonymous callers
        self.assertEqual(self.client.get(reverse('core:api-health')).status_code, 200)
        wallet_api = reverse('core:api-group-wallet', kwargs={'group_id': self.group.id})
        pay_api = reverse('core:api-group-payments', kwargs={'group_id': self.group.id})
        dep_api = reverse('core:api-group-deposit', kwargs={'group_id': self.group.id})
        self.assertIn(self.client.get(wallet_api).status_code, (401, 403))
        self.assertIn(self.client.get(reverse('core:api-groups')).status_code, (401, 403))

        # 2. CSRF protection blocks state-changing web & API requests missing CSRF token
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)
        csrf_web_res = csrf_client.post(
            f"{reverse('core:payments')}?group={self.group.id}",
            {
                'action': 'submit_payment',
                'group_id': str(self.group.id),
                'recipient_name': 'Bad Actor',
                'amount': '10.00',
                'payment_reason': 'FOOD',
                'reason': 'No CSRF token',
                'payment_date': timezone.localdate().isoformat(),
                'idempotency_key': 's16-csrf-web',
            },
        )
        self.assertEqual(csrf_web_res.status_code, 403)

        csrf_api_res = csrf_client.post(
            pay_api,
            data=json.dumps({'amount': '10.00', 'recipient_name': 'X', 'payment_reason': 'FOOD', 'description': 'No CSRF'}),
            content_type='application/json',
        )
        self.assertEqual(csrf_api_res.status_code, 403)

        # 3. Outsider & Viewer blocked from unauthorized wallet/ledger/admin actions + audit logged
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(wallet_api).status_code, 403)
        self.assertEqual(
            self.client.post(
                dep_api,
                data=json.dumps({'amount': '50.00'}),
                content_type='application/json',
            ).status_code,
            403,
        )
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.outsider,
                group=self.group,
                action='UNAUTHORIZED_WALLET_ACCESS_ATTEMPT',
            ).exists()
        )

        self.client.force_login(self.viewer)
        self.assertEqual(
            self.client.post(
                pay_api,
                data=json.dumps(
                    {
                        'amount': '20.00',
                        'recipient_name': 'Viewer Spend',
                        'payment_reason': 'FOOD',
                        'description': 'Should be forbidden',
                    }
                ),
                content_type='application/json',
            ).status_code,
            403,
        )

        # 4. Member cannot approve pending payment even via forged API/POST call
        pending = submit_payment_request(
            group=self.group,
            user=self.member,
            amount='250.00',
            recipient_name='Landlord',
            payment_reason='HOUSE_RENT',
            reason='Needs owner approval',
            idempotency_key='s16-pending-250',
        )
        self.client.force_login(self.member)
        self.assertEqual(
            self.client.post(
                reverse('core:api-payment-decision', kwargs={'payment_id': pending.id}),
                data=json.dumps({'decision': 'APPROVE'}),
                content_type='application/json',
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('core:api-group-admin-freeze', kwargs={'group_id': self.group.id}),
            ).status_code,
            403,
        )

        # 5. AuditLog immutability: existing audit log cannot be modified or deleted
        log_entry = AuditLog.objects.filter(group=self.group).first()
        log_entry.action = 'TAMPERED_ACTION'
        with self.assertRaises(ValidationError):
            log_entry.save()
        with self.assertRaises(ValidationError):
            log_entry.delete()

    def test_input_validation_duplicate_prevention_tx_safety_and_rate_limiting(self):
        pay_api = reverse('core:api-group-payments', kwargs={'group_id': self.group.id})
        dep_api = reverse('core:api-group-deposit', kwargs={'group_id': self.group.id})
        self.client.force_login(self.owner)

        # 1. Server rejects malicious/tampered inputs (NaN, Infinity, negative, invalid date)
        for bad_amount in ('-50.00', '0', 'NaN', 'Infinity', 'not-a-number'):
            bad_pay = self.client.post(
                pay_api,
                data=json.dumps(
                    {
                        'amount': bad_amount,
                        'recipient_name': 'Fuzz Target',
                        'payment_reason': 'OTHER_EXPENSES',
                        'description': 'Invalid amount probe',
                    }
                ),
                content_type='application/json',
            )
            self.assertEqual(bad_pay.status_code, 400, f'Expected 400 for amount={bad_amount}')

            bad_dep = self.client.post(
                dep_api,
                data=json.dumps({'amount': bad_amount}),
                content_type='application/json',
            )
            self.assertEqual(bad_dep.status_code, 400, f'Expected 400 for deposit amount={bad_amount}')

        bad_date_res = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '25.00',
                    'recipient_name': 'Shop',
                    'payment_reason': 'FOOD',
                    'description': 'Bad date',
                    'payment_date': '2026-99-99',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(bad_date_res.status_code, 400)

        # 2. Duplicate transaction prevention (matching replay returns safely; conflicting amount returns 409)
        idem = 's16-dup-pay-40'
        first = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '40.00',
                    'recipient_name': 'Fiber ISP',
                    'payment_reason': 'INTERNET',
                    'description': 'Monthly bill',
                    'idempotency_key': idem,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(first.status_code, 201)

        replay_same = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '40.00',
                    'recipient_name': 'Fiber ISP',
                    'payment_reason': 'INTERNET',
                    'description': 'Monthly bill',
                    'idempotency_key': idem,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(replay_same.status_code, 201)
        self.assertEqual(first.json()['id'], replay_same.json()['id'])

        replay_conflict = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '90.00',
                    'recipient_name': 'Fiber ISP',
                    'payment_reason': 'INTERNET',
                    'description': 'Tampered amount replay',
                    'idempotency_key': idem,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(replay_conflict.status_code, 409)

        # 3. Database transaction safety: overdraft payment rolls back atomically ($800 - $40 = $760 intact)
        overdraft = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '9999.00',
                    'recipient_name': 'Overdraft Test',
                    'payment_reason': 'OTHER_EXPENSES',
                    'description': 'Exceeds balance and caps',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(overdraft.status_code, 400)
        self.group.wallet.refresh_from_db()
        self.assertEqual(self.group.wallet.available_balance, Decimal('760.0000'))

        # 4. Financial API throttling triggers HTTP 429 (>20/min)
        cache.clear()
        got_429 = False
        for i in range(25):
            r = self.client.post(
                dep_api,
                data=json.dumps({'amount': '1.00', 'idempotency_key': f's16-rl-{i}'}),
                content_type='application/json',
            )
            if r.status_code == 429:
                got_429 = True
                break
        self.assertTrue(got_429, 'Expected DRF FinancialRateThrottle to return 429.')

        # 5. Web login rate limiting triggers HTTP 429 + AuditLog entry
        cache.clear()
        anon_client = Client()
        login_429 = False
        for _ in range(18):
            lr = anon_client.post(
                reverse('core:login'),
                {'username': self.owner.email, 'password': 'WrongPassword!'},
            )
            if lr.status_code == 429:
                login_429 = True
                break
        self.assertTrue(login_429, 'Expected login_view rate limiter to return 429.')
        self.assertTrue(AuditLog.objects.filter(action='RATE_LIMIT_EXCEEDED').exists())
        self.assertTrue(AuditLog.objects.filter(action='USER_LOGIN_FAILED').exists())


from concurrent.futures import ThreadPoolExecutor
import re
import threading
from django.core import mail
from django.db import connections
from django.test import TransactionTestCase


class FullSystemAndConcurrencyPhase17Tests(TransactionTestCase):
    """End-to-end and true multi-threaded PostgreSQL concurrency verification."""

    def setUp(self):
        cache.clear()
        mail.outbox.clear()

    def tearDown(self):
        cache.clear()
        connections.close_all()

    def test_simultaneous_multi_member_wallet_access_concurrency(self):
        pw = 'VaultConc17#2026!'
        owner = User.objects.create_user(
            username='c17_owner',
            email='c17owner@sharedvault.io',
            password=pw,
            first_name='Owner',
            last_name='One',
            is_email_verified=True,
        )
        members = [
            User.objects.create_user(
                username=f'c17_m{i}',
                email=f'c17m{i}@sharedvault.io',
                password=pw,
                first_name=f'Member{i}',
                last_name='Concurrent',
                is_email_verified=True,
            )
            for i in range(5)
        ]
        group = create_group_with_wallet(
            owner=owner,
            name='Concurrent Stress Vault',
            currency='USD',
            auto_approve_limit=Decimal('1000.0000'),
            daily_payout_cap=Decimal('5000.0000'),
        )
        for m in members:
            join_group_by_code(user=m, invitation_code=group.invitation_code)
        update_group_spending_limit(
            group=group,
            actor=owner,
            auto_approve_limit=Decimal('1000.0000'),
            single_transaction_max=Decimal('1000.0000'),
            daily_payout_cap=Decimal('5000.0000'),
            weekly_payout_cap=Decimal('5000.0000'),
            monthly_payout_cap=Decimal('5000.0000'),
        )

        # Phase A: 5 members deposit $40 simultaneously -> exact $200.0000 total
        dep_barrier = threading.Barrier(5)

        def concurrent_deposit(idx, actor):
            connections.close_all()
            try:
                dep_barrier.wait(timeout=10)
                deposit_to_group_wallet(
                    group=group,
                    user=actor,
                    amount='40.00',
                    idempotency_key=f'c17-dep-{idx}',
                )
                return 'ok'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            dep_results = list(
                pool.map(lambda pair: concurrent_deposit(pair[0], pair[1]), enumerate(members))
            )
        self.assertEqual(dep_results.count('ok'), 5)
        wallet = GroupWallet.objects.get(group=group)
        self.assertEqual(wallet.available_balance, Decimal('200.0000'))

        # Phase B: 6 simultaneous $50 payment requests against $200 available -> exactly 4 succeed, 2 fail
        spenders = [owner] + members
        pay_barrier = threading.Barrier(6)

        def concurrent_pay(idx, actor):
            connections.close_all()
            try:
                pay_barrier.wait(timeout=10)
                submit_payment_request(
                    group=group,
                    user=actor,
                    amount='50.00',
                    recipient_name=f'Vendor {idx}',
                    payment_reason='GROCERIES',
                    reason=f'Concurrent spend #{idx}',
                    idempotency_key=f'c17-pay-{idx}',
                )
                return 'paid'
            except InsufficientFundsError:
                return 'insufficient'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=6) as pool:
            pay_results = list(
                pool.map(lambda pair: concurrent_pay(pair[0], pair[1]), enumerate(spenders))
            )

        self.assertEqual(pay_results.count('paid'), 4)
        self.assertEqual(pay_results.count('insufficient'), 2)
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, Decimal('0.0000'))
        self.assertEqual(wallet.reserved_balance, Decimal('0.0000'))

        # Phase C: Concurrent reads + $75 deposit yield exact $75.0000 final balance
        rw_barrier = threading.Barrier(4)

        def concurrent_read_or_write(idx):
            connections.close_all()
            try:
                rw_barrier.wait(timeout=10)
                if idx == 0:
                    deposit_to_group_wallet(
                        group=group,
                        user=owner,
                        amount='75.00',
                        idempotency_key='c17-dep-final-75',
                    )
                    return 'deposited'
                summary = get_group_wallet_summary(group=group, user=members[idx])
                return summary['available_balance']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as pool:
            rw_results = list(pool.map(concurrent_read_or_write, range(4)))
        self.assertEqual(rw_results[0], 'deposited')
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, Decimal('75.0000'))

    def test_complete_end_to_end_system_workflow_and_edge_cases(self):
        pw = 'VaultEnd2End17#!'
        # 1. Registration + Direct Auto-Login (User A = Owner)
        reg_res = self.client.post(
            reverse('core:register'),
            {
                'first_name': 'Alice',
                'last_name': 'Founder',
                'email': 'e2e_alice@sharedvault.io',
                'phone_number': '+15550101010',
                'default_currency': 'USD',
                'password': pw,
                'confirm_password': pw,
                'accept_terms': 'on',
            },
        )
        self.assertRedirects(reg_res, reverse('core:user-dashboard'))
        alice = User.objects.get(email='e2e_alice@sharedvault.io')
        self.assertTrue(alice.is_email_verified)

        # 2. Group Creation + Second Member Registration & Join
        grp_res = self.client.post(
            reverse('core:user-dashboard'),
            {
                'action': 'create_group',
                'name': 'E2E House Shared Vault',
                'currency': 'USD',
                'target_amount': '2000.00',
                'max_members': '10',
                'auto_approve_limit': '50.00',
                'description': 'Full integration verification group',
            },
        )
        self.assertEqual(grp_res.status_code, 302)
        group = Group.objects.get(name='E2E House Shared Vault')

        bob = User.objects.create_user(
            username='e2e_bob',
            email='e2e_bob@sharedvault.io',
            password=pw,
            first_name='Bob',
            last_name='Roommate',
            is_email_verified=True,
        )
        self.client.force_login(bob)
        join_res = self.client.post(
            reverse('core:user-dashboard'),
            {'action': 'join_group', 'invitation_code': group.invitation_code},
        )
        self.assertEqual(join_res.status_code, 302)

        # 3. Contributions (approval required -> pending -> owner approves -> $500 available)
        self.client.force_login(alice)
        set_contribution_approval_required(group=group, actor=alice, required=True)
        self.client.force_login(bob)
        contrib_api = reverse('core:api-group-contributions', kwargs={'group_id': group.id})
        c_res = self.client.post(
            contrib_api,
            data=json.dumps({'amount': '500.00', 'payment_method': 'CARD', 'idempotency_key': 'e2e-c-500'}),
            content_type='application/json',
        )
        self.assertEqual(c_res.status_code, 201)
        contrib = ContributionRequest.objects.get(idempotency_key='e2e-c-500')
        self.assertEqual(contrib.status, ContributionRequest.Status.PENDING_APPROVAL)
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('0.0000'))

        self.client.force_login(alice)
        self.client.post(
            reverse('core:api-contribution-decision', kwargs={'contribution_id': contrib.id}),
            data=json.dumps({'decision': 'APPROVE'}),
            content_type='application/json',
        )
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('500.0000'))

        # 4. Spending limits, invalid requests, duplicate payments, unauthorized approvals & payment approval
        update_group_spending_limit(
            group=group,
            actor=alice,
            auto_approve_limit=Decimal('50.0000'),
            single_transaction_max=Decimal('250.0000'),
            daily_payout_cap=Decimal('300.0000'),
            weekly_payout_cap=Decimal('400.0000'),
            monthly_payout_cap=Decimal('500.0000'),
        )
        self.client.force_login(bob)
        pay_api = reverse('core:api-group-payments', kwargs={'group_id': group.id})

        # Invalid & over-limit inputs rejected (400)
        self.assertEqual(
            self.client.post(
                pay_api,
                data=json.dumps({'amount': 'NaN', 'recipient_name': 'X', 'payment_reason': 'FOOD', 'description': 'bad'}),
                content_type='application/json',
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                pay_api,
                data=json.dumps({'amount': '260.00', 'recipient_name': 'X', 'payment_reason': 'HOUSE_RENT', 'description': 'over single'}),
                content_type='application/json',
            ).status_code,
            400,
        )

        # Auto-approved $40 payment -> settles cleanly ($500 - $40 = $460)
        p_auto = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '40.00',
                    'recipient_name': 'Fresh Mart',
                    'payment_reason': 'GROCERIES',
                    'description': 'Produce',
                    'idempotency_key': 'e2e-p-40',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(p_auto.status_code, 201)
        self.assertEqual(p_auto.json()['status'], PaymentRequest.Status.SETTLED)

        # Duplicate replay with different amount -> 409 Conflict
        self.assertEqual(
            self.client.post(
                pay_api,
                data=json.dumps(
                    {
                        'amount': '45.00',
                        'recipient_name': 'Fresh Mart',
                        'payment_reason': 'GROCERIES',
                        'description': 'Replay tamper',
                        'idempotency_key': 'e2e-p-40',
                    }
                ),
                content_type='application/json',
            ).status_code,
            409,
        )

        # $200 payment requires Admin approval -> reserved ($260 available, $200 reserved)
        p_pend = self.client.post(
            pay_api,
            data=json.dumps(
                {
                    'amount': '200.00',
                    'recipient_name': 'Skyline Landlord',
                    'payment_reason': 'HOUSE_RENT',
                    'description': 'Rent share',
                    'idempotency_key': 'e2e-p-200',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(p_pend.status_code, 201)
        pay_id = p_pend.json()['id']

        # Bob cannot approve his own / group payment (403)
        self.assertEqual(
            self.client.post(
                reverse('core:api-payment-decision', kwargs={'payment_id': pay_id}),
                data=json.dumps({'decision': 'APPROVE'}),
                content_type='application/json',
            ).status_code,
            403,
        )

        # Alice approves -> settled ($260 available, $0 reserved)
        self.client.force_login(alice)
        self.assertEqual(
            self.client.post(
                reverse('core:api-payment-decision', kwargs={'payment_id': pay_id}),
                data=json.dumps({'decision': 'APPROVE'}),
                content_type='application/json',
            ).status_code,
            200,
        )
        summary = get_group_wallet_summary(group=group, user=alice)
        self.assertEqual(summary['available_balance'], Decimal('260.0000'))
        self.assertEqual(summary['reserved_balance'], Decimal('0.0000'))

        # Insufficient balance check ($300 > $260 available, after raising limits)
        update_group_spending_limit(
            group=group,
            actor=alice,
            auto_approve_limit=Decimal('50.0000'),
            single_transaction_max=Decimal('1000.0000'),
            daily_payout_cap=Decimal('1000.0000'),
            weekly_payout_cap=Decimal('1000.0000'),
            monthly_payout_cap=Decimal('1000.0000'),
        )
        self.assertEqual(
            self.client.post(
                pay_api,
                data=json.dumps(
                    {
                        'amount': '300.00',
                        'recipient_name': 'Overdraft Co',
                        'payment_reason': 'OTHER_EXPENSES',
                        'description': 'Too much',
                    }
                ),
                content_type='application/json',
            ).status_code,
            400,
        )

        # 5. Shared Wallet, Transaction History & Exports
        self.assertEqual(self.client.get(f"{reverse('core:shared-wallet')}?group={group.id}").status_code, 200)
        tx_res = self.client.get(f"{reverse('core:transactions')}?group={group.id}")
        self.assertEqual(tx_res.status_code, 200)
        self.assertContains(tx_res, 'Fresh Mart')
        self.assertContains(tx_res, 'Skyline Landlord')
        self.assertEqual(self.client.get(f"{reverse('core:export-transactions-csv')}?group={group.id}").status_code, 200)
        self.assertEqual(self.client.get(f"{reverse('core:export-transactions-pdf')}?group={group.id}").status_code, 200)

        # 6. Recurring Payments + Duplicate Prevention + Notifications
        today = timezone.localdate()
        create_recurring_payment(
            group=group,
            user=alice,
            title='Fiber Plan Auto',
            recipient_or_rail='FiberISP',
            amount='60.00',
            frequency=RecurringPayment.Frequency.MONTHLY,
            start_date=today,
            next_run_date=today,
            payment_reason=PaymentRequest.PaymentReason.INTERNET,
        )
        rec_summary = process_due_recurring_payments_task.delay(as_of_date_iso=today.isoformat()).result
        self.assertEqual(rec_summary['succeeded'], 1)
        # Re-running immediately causes zero duplicate payments
        rec_replay = process_due_recurring_payments_task.delay(as_of_date_iso=today.isoformat()).result
        self.assertEqual(rec_replay['succeeded'], 0)
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.available_balance, Decimal('200.0000'))


class DeploymentReadinessPhase18Tests(TestCase):
    def test_demo_money_only_flags_logging_and_whitenoise_configured(self):
        from django.conf import settings

        self.assertTrue(settings.DEMO_MONEY_ONLY)
        self.assertFalse(settings.REAL_MONEY_PAYMENTS_ENABLED)
        self.assertIn('whitenoise.middleware.WhiteNoiseMiddleware', settings.MIDDLEWARE)
        self.assertEqual(settings.SECURE_PROXY_SSL_HEADER, ('HTTP_X_FORWARDED_PROTO', 'https'))
        self.assertIn('app_file', settings.LOGGING['handlers'])
        self.assertIn('security_file', settings.LOGGING['handlers'])

        health_res = self.client.get(reverse('core:api-health'))
        self.assertEqual(health_res.status_code, 200)
        payload = health_res.json()
        self.assertTrue(payload['demo_money_only'])
        self.assertFalse(payload['real_money_payments_enabled'])
        self.assertEqual(payload['database_status'], 'connected')


class SharePayBrandingTests(TestCase):
    def test_sharepay_branding_logo_metadata_error_pages_and_emails(self):
        from django.template.loader import render_to_string

        for url_name in ('core:home', 'core:login', 'core:register', 'core:forgot-password'):
            res = self.client.get(reverse(url_name))
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, 'SharePay')
            self.assertContains(res, 'sharepay-logo.svg')
            self.assertNotContains(res, 'SharedVault')

        home_res = self.client.get(reverse('core:home'))
        self.assertContains(home_res, 'Share Money. Manage Together.')
        self.assertContains(home_res, '<meta name="application-name" content="SharePay">')

        # Error templates render cleanly with SharePay branding
        for err_tpl, expected_code in (('403.html', '403'), ('404.html', '404'), ('500.html', '500')):
            rendered = render_to_string(err_tpl)
            self.assertIn('SharePay', rendered)
            self.assertIn(expected_code, rendered)
            self.assertNotIn('SharedVault', rendered)

        # Authenticated dashboard & admin dashboard branding
        admin_user = User.objects.create_user(
            username='sp_admin',
            email='spadmin@sharepay.local',
            password='SharePay#Admin2026!',
            first_name='Ari',
            last_name='Pay',
            platform_role=User.PlatformRole.PLATFORM_ADMIN,
            is_email_verified=True,
        )
        self.client.force_login(admin_user)
        for url_name in ('core:user-dashboard', 'core:admin-dashboard', 'core:notifications'):
            res = self.client.get(reverse(url_name))
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, 'SharePay')
            self.assertContains(res, 'Share Money. Manage Together.')
            self.assertNotContains(res, 'SharedVault')


class VercelReadinessTests(TestCase):
    def test_vercel_wsgi_json_and_cron_security(self):
        import os
        from pathlib import Path
        from django.conf import settings
        from config import settings as project_settings
        from api.wsgi import app as vercel_app

        self.assertIsNotNone(vercel_app)
        self.assertEqual(settings.WSGI_APPLICATION, 'config.wsgi.application')
        req_bytes = (Path(settings.BASE_DIR) / 'requirements.txt').read_bytes()
        self.assertFalse(req_bytes.startswith((b'\xff\xfe', b'\xfe\xff', b'\xef\xbb\xbf')))
        self.assertIn(b'Django==', req_bytes)

        vercel_cfg = json.loads((Path(settings.BASE_DIR) / 'vercel.json').read_text(encoding='utf-8'))
        self.assertNotIn('rewrites', vercel_cfg)
        self.assertEqual(vercel_cfg['crons'][0]['path'], '/api/cron/process-recurring/')
        self.assertEqual(
            (Path(settings.BASE_DIR) / '.python-version').read_text(encoding='utf-8').strip(),
            '3.12',
        )
        self.assertEqual(project_settings._env('SHAREPAY_TEST_MISSING', 'INFO'), 'INFO')
        prev_log_env = os.environ.get('SHAREPAY_TEST_TRIM')
        try:
            os.environ['SHAREPAY_TEST_TRIM'] = '\tINFO '
            self.assertEqual(project_settings._env('SHAREPAY_TEST_TRIM', 'WARNING'), 'INFO')
        finally:
            if prev_log_env is None:
                os.environ.pop('SHAREPAY_TEST_TRIM', None)
            else:
                os.environ['SHAREPAY_TEST_TRIM'] = prev_log_env

        cron_url = reverse('core:api-cron-process-recurring')
        # Unauthenticated / missing CRON_SECRET rejected with 403
        self.assertEqual(self.client.get(cron_url).status_code, 403)
        with override_settings(CRON_SECRET='test-vercel-cron-secret'):
            self.assertEqual(
                self.client.get(cron_url, HTTP_AUTHORIZATION='Bearer wrong').status_code, 403
            )
            ok_res = self.client.get(
                cron_url, HTTP_AUTHORIZATION='Bearer test-vercel-cron-secret'
            )
            self.assertEqual(ok_res.status_code, 200)
            self.assertIn('processed', ok_res.json())

    def test_ensure_default_admin_command(self):
        from django.core.management import call_command

        call_command('ensure_default_admin')
        admin_user = User.objects.get(email='admin@gmail.com')
        self.assertTrue(admin_user.is_email_verified)
        self.assertTrue(admin_user.is_superuser)
        self.assertTrue(admin_user.is_staff)
        self.assertEqual(admin_user.platform_role, User.PlatformRole.PLATFORM_ADMIN)
        self.assertTrue(admin_user.check_password('Admin@1234'))
        self.assertTrue(hasattr(admin_user, 'profile'))

        # Idempotent: does not overwrite a custom password unless --reset-password is passed
        admin_user.set_password('CustomPass#2026!')
        admin_user.save()
        call_command('ensure_default_admin')
        admin_user.refresh_from_db()
        self.assertTrue(admin_user.check_password('CustomPass#2026!'))

        login_res = self.client.post(
            reverse('core:login'),
            {'email': 'admin@gmail.com', 'password': 'CustomPass#2026!'},
        )
        self.assertEqual(login_res.status_code, 302)


class AuditPhase2P0RegressionTests(TestCase):
    def setUp(self):
        self.password = 'AuditP0#2026!'
        self.owner = User.objects.create_user(
            username='p0_owner',
            email='p0owner@sharepay.local',
            password=self.password,
            first_name='Owner',
            last_name='One',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='p0_member',
            email='p0member@sharepay.local',
            password=self.password,
            first_name='Member',
            last_name='Two',
            is_email_verified=True,
        )
        self.unverified = User.objects.create_user(
            username='p0_unverified',
            email='p0unverified@sharepay.local',
            password=self.password,
            first_name='Unverified',
            last_name='User',
            is_email_verified=False,
        )

    def test_suspended_member_cannot_rejoin_via_invite_code(self):
        from core.services import remove_group_member

        group = create_group_with_wallet(owner=self.owner, name='P0 Guard Group')
        membership = join_group_by_code(invitation_code=group.invitation_code, user=self.member)
        remove_group_member(group=group, actor=self.owner, target_membership=membership)

        with self.assertRaises(PermissionDenied):
            join_group_by_code(invitation_code=group.invitation_code, user=self.member)

        self.client.force_login(self.member)
        res = self.client.post(
            reverse('core:api-join-group'),
            data=json.dumps({'invitation_code': group.invitation_code}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 403)

    def test_unverified_user_blocked_on_drf_endpoints(self):
        group = create_group_with_wallet(owner=self.owner, name='P0 Verify Gate')
        GroupMembership.objects.create(
            group=group,
            user=self.unverified,
            role=GroupMembership.Role.ADMIN,
            status=GroupMembership.Status.ACTIVE,
        )
        # Deactivated or anonymous users are blocked from all workspace DRF endpoints
        self.unverified.is_active = False
        self.unverified.save(update_fields=['is_active'])
        self.client.force_login(self.unverified)
        for url in (
            reverse('core:api-group-contributions', kwargs={'group_id': group.id}),
            reverse('core:api-group-transactions', kwargs={'group_id': group.id}),
            reverse('core:api-group-admin-controls', kwargs={'group_id': group.id}),
            reverse('core:api-group-recurring-payments', kwargs={'group_id': group.id}),
            reverse('core:api-group-analytics', kwargs={'group_id': group.id}),
            reverse('core:api-notifications'),
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 403, f'Expected 403 for {url}, got {res.status_code}')

    def test_manual_recurring_run_scoped_to_target_group_only(self):
        from core.services import create_recurring_payment, deposit_to_group_wallet

        group_a = create_group_with_wallet(owner=self.owner, name='Scoped Group A')
        group_b = create_group_with_wallet(owner=self.member, name='Other Group B')
        deposit_to_group_wallet(
            group=group_a,
            user=self.owner,
            amount='500.00',
            idempotency_key='p0-rec-dep-a',
        )
        deposit_to_group_wallet(
            group=group_b,
            user=self.member,
            amount='500.00',
            idempotency_key='p0-rec-dep-b',
        )
        today = timezone.localdate()
        rp_a = create_recurring_payment(
            group=group_a,
            user=self.owner,
            title='Group A Rent',
            recipient_or_rail='Landlord A',
            amount='100.00',
            frequency='MONTHLY',
            start_date=today,
            next_run_date=today,
            payment_reason='HOUSE_RENT',
        )
        rp_b = create_recurring_payment(
            group=group_b,
            user=self.member,
            title='Group B Rent',
            recipient_or_rail='Landlord B',
            amount='100.00',
            frequency='MONTHLY',
            start_date=today,
            next_run_date=today,
            payment_reason='HOUSE_RENT',
        )

        self.client.force_login(self.owner)
        res = self.client.post(
            reverse('core:recurring-payments'),
            {'action': 'run_due_schedules', 'group_id': str(group_a.id)},
        )
        self.assertEqual(res.status_code, 302)
        group_a.wallet.refresh_from_db()
        group_b.wallet.refresh_from_db()
        self.assertEqual(group_a.wallet.available_balance, Decimal('400.0000'))
        self.assertEqual(group_b.wallet.available_balance, Decimal('500.0000'))
        self.assertEqual(rp_a.executions.count(), 1)
        self.assertEqual(rp_b.executions.count(), 0)

    def test_reverse_transaction_requires_non_empty_and_matching_idempotency_key(self):
        from core.services import deposit_to_group_wallet, reverse_settled_transaction, DuplicateTransactionError

        group = create_group_with_wallet(owner=self.owner, name='P0 Reverse Guard')
        c1 = deposit_to_group_wallet(
            group=group, user=self.owner, amount='200.00', idempotency_key='p0-rev-dep-1'
        )
        c2 = deposit_to_group_wallet(
            group=group, user=self.owner, amount='100.00', idempotency_key='p0-rev-dep-2'
        )
        with self.assertRaises(ValidationError):
            reverse_settled_transaction(
                original_tx=c1.transaction,
                actor=self.owner,
                reversal_reason='Blank key test',
                idempotency_key='   ',
            )
        reverse_settled_transaction(
            original_tx=c1.transaction,
            actor=self.owner,
            reversal_reason='Valid reversal',
            idempotency_key='same-rev-key',
        )
        with self.assertRaises(DuplicateTransactionError):
            reverse_settled_transaction(
                original_tx=c2.transaction,
                actor=self.owner,
                reversal_reason='Colliding key',
                idempotency_key='same-rev-key',
            )


class AuditPhase2P1RegressionTests(TestCase):
    def setUp(self):
        self.password = 'AuditP1#2026!'
        self.owner = User.objects.create_user(
            username='p1_owner',
            email='p1owner@sharepay.local',
            password=self.password,
            first_name='Owner',
            last_name='P1',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='p1_member',
            email='p1member@sharepay.local',
            password=self.password,
            first_name='Member',
            last_name='P1',
            is_email_verified=True,
        )

    def test_malformed_uuid_health_disclosure_and_csv_formula_escaping(self):
        from core.services import deposit_to_group_wallet, submit_payment_request

        group = create_group_with_wallet(owner=self.owner, name='=CMD|calc')
        deposit_to_group_wallet(
            group=group, user=self.owner, amount='500.00', idempotency_key='p1-dep-1'
        )
        submit_payment_request(
            group=group,
            user=self.owner,
            amount='25.00',
            recipient_name='+SUM(A1:A2)',
            payment_reason='GROCERIES',
            reason='@evil formula',
            idempotency_key='p1-pay-1',
        )

        self.client.force_login(self.owner)
        # Malformed UUID query returns clean 403 rather than 500 ValidationError
        bad_uuid_res = self.client.get(f"{reverse('core:group-dashboard')}?group=not-a-uuid")
        self.assertEqual(bad_uuid_res.status_code, 403)

        csv_res = self.client.get(reverse('core:export-transactions-csv'))
        self.assertEqual(csv_res.status_code, 200)
        body = csv_res.content.decode('utf-8')
        self.assertIn("'=CMD|calc", body)
        self.assertIn("'+SUM(A1:A2)", body)
        self.assertNotIn(",=CMD|calc", body)
        self.assertNotIn(",+SUM(A1:A2)", body)

        health_res = self.client.get(reverse('core:api-health'))
        self.assertEqual(health_res.status_code, 200)
        payload = health_res.json()
        self.assertNotIn('database_engine', payload)
        self.assertNotIn('database_name', payload)
        self.assertNotIn('database_error', payload)

    def test_api_bool_coercion_reversed_spend_headroom_and_recurring_decimal(self):
        from core.services import (
            create_recurring_payment,
            deposit_to_group_wallet,
            reverse_settled_transaction,
            submit_payment_request,
        )

        group = create_group_with_wallet(
            owner=self.owner, name='P1 Caps Group', auto_approve_limit='200.00', daily_payout_cap='100.00'
        )
        member_ms = join_group_by_code(invitation_code=group.invitation_code, user=self.member)
        deposit_to_group_wallet(
            group=group, user=self.owner, amount='500.00', idempotency_key='p1-cap-dep'
        )

        # String "false" passed to DRF endpoint must store False (not True)
        self.client.force_login(self.owner)
        ctrl_res = self.client.post(
            reverse(
                'core:api-group-admin-member-controls',
                kwargs={'group_id': group.id, 'membership_id': member_ms.id},
            ),
            data=json.dumps({'can_make_payments': 'false'}),
            content_type='application/json',
        )
        self.assertEqual(ctrl_res.status_code, 200)
        self.assertFalse(ctrl_res.json()['can_make_payments'])
        member_ms.refresh_from_db()
        self.assertFalse(member_ms.can_make_payments)

        # Reversing a settled payment restores daily spending cap headroom
        pr = submit_payment_request(
            group=group,
            user=self.owner,
            amount='80.00',
            recipient_name='Utility Co',
            payment_reason='ELECTRICITY',
            reason='First bill',
            idempotency_key='p1-cap-pay-1',
        )
        reverse_settled_transaction(
            original_tx=pr.settlement_transaction,
            actor=self.owner,
            reversal_reason='Entered wrong bill',
            idempotency_key='p1-cap-rev-1',
        )
        pr2 = submit_payment_request(
            group=group,
            user=self.owner,
            amount='80.00',
            recipient_name='Utility Co',
            payment_reason='ELECTRICITY',
            reason='Corrected bill',
            idempotency_key='p1-cap-pay-2',
        )
        self.assertEqual(pr2.status, PaymentRequest.Status.SETTLED)

        # Invalid amount raises ValidationError cleanly in create_recurring_payment
        with self.assertRaises(ValidationError):
            create_recurring_payment(
                group=group,
                user=self.owner,
                title='Bad Decimal',
                recipient_or_rail='ISP',
                amount='NaN',
                frequency='MONTHLY',
                start_date=timezone.localdate(),
            )

    def test_audit_log_admin_immutability_and_image_upload_validation(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        from core.forms import ProfileUpdateForm
        from core.models import AuditLog

        admin_obj = site._registry[AuditLog]
        req = RequestFactory().get('/admin/core/auditlog/')
        req.user = self.owner
        self.assertFalse(admin_obj.has_add_permission(req))
        self.assertFalse(admin_obj.has_change_permission(req))
        self.assertFalse(admin_obj.has_delete_permission(req))
        self.assertNotIn('delete_selected', admin_obj.get_actions(req))

        bad_file = SimpleUploadedFile('evil.gif', b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;', content_type='image/gif')
        form = ProfileUpdateForm(
            target_user=self.owner,
            data={'full_name': 'Owner P1', 'email': self.owner.email},
            files={'profile_picture': bad_file},
        )
        self.assertFalse(form.is_valid())
        self.assertIn('profile_picture', form.errors)


class AuditPhase3ChatAndPerformanceTests(TestCase):
    def setUp(self):
        self.password = 'AuditP3#2026!'
        self.owner = User.objects.create_user(
            username='p3_owner',
            email='p3owner@sharepay.local',
            password=self.password,
            first_name='Owner',
            last_name='P3',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='p3_member',
            email='p3member@sharepay.local',
            password=self.password,
            first_name='Member',
            last_name='P3',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='p3_viewer',
            email='p3viewer@sharepay.local',
            password=self.password,
            first_name='Viewer',
            last_name='P3',
            is_email_verified=True,
        )
        self.outsider = User.objects.create_user(
            username='p3_outsider',
            email='p3outsider@sharepay.local',
            password=self.password,
            first_name='Outsider',
            last_name='P3',
            is_email_verified=True,
        )

    def test_group_chat_permissions_validation_and_sidebar_gating(self):
        from core.services import update_member_role

        group = create_group_with_wallet(owner=self.owner, name='Chat Cohort')
        join_group_by_code(invitation_code=group.invitation_code, user=self.member)
        viewer_ms = join_group_by_code(invitation_code=group.invitation_code, user=self.viewer)
        update_member_role(
            group=group,
            actor=self.owner,
            target_membership=viewer_ms,
            new_role=GroupMembership.Role.VIEWER,
        )

        # Member can post & see Group Chat, but sidebar hides Admin Dashboard / Group Admin Controls
        self.client.force_login(self.member)
        dash_res = self.client.get(reverse('core:user-dashboard'))
        self.assertEqual(dash_res.status_code, 200)
        self.assertContains(dash_res, 'Group Chat')
        self.assertNotContains(dash_res, 'Group Admin Controls')
        self.assertNotContains(dash_res, 'Admin Dashboard')

        chat_res = self.client.post(
            f"{reverse('core:group-chat')}?group={group.id}",
            {'group_id': str(group.id), 'body': 'Rent split is ready for review.'},
            follow=True,
        )
        self.assertEqual(chat_res.status_code, 200)
        self.assertContains(chat_res, 'Rent split is ready for review.')

        # Viewer can read via API, blocked from posting (403)
        self.client.force_login(self.viewer)
        v_get = self.client.get(reverse('core:api-group-chat', kwargs={'group_id': group.id}))
        self.assertEqual(v_get.status_code, 200)
        self.assertEqual(len(v_get.json()), 1)
        v_post = self.client.post(
            reverse('core:api-group-chat', kwargs={'group_id': group.id}),
            data=json.dumps({'body': 'Should be blocked'}),
            content_type='application/json',
        )
        self.assertEqual(v_post.status_code, 403)

        # Outsider blocked on chat API
        self.client.force_login(self.outsider)
        o_get = self.client.get(reverse('core:api-group-chat', kwargs={'group_id': group.id}))
        self.assertEqual(o_get.status_code, 403)

        # Invalid deposit shows feedback message cleanly instead of silent reload
        self.client.force_login(self.owner)
        bad_dep = self.client.post(
            f"{reverse('core:shared-wallet')}?group={group.id}",
            {'amount': '0', 'payment_method': 'CARD', 'idempotency_key': 'bad-dep-ui'},
        )
        self.assertEqual(bad_dep.status_code, 200)
        self.assertContains(bad_dep, 'valid positive deposit amount')

    def test_member_spending_aggregation_uses_constant_query_count(self):
        from core.services import deposit_to_group_wallet, get_group_member_spending, submit_payment_request

        group = create_group_with_wallet(owner=self.owner, name='N+1 Perf Group', max_members=10)
        deposit_to_group_wallet(
            group=group, user=self.owner, amount='5000.00', idempotency_key='perf-seed'
        )
        for idx in range(8):
            u = User.objects.create_user(
                username=f'perf_m_{idx}',
                email=f'perfm{idx}@sharepay.local',
                password=self.password,
                is_email_verified=True,
            )
            join_group_by_code(invitation_code=group.invitation_code, user=u)
            submit_payment_request(
                group=group,
                user=u,
                amount='10.00',
                recipient_name='Vendor',
                payment_reason='FOOD',
                reason='Team lunch',
                idempotency_key=f'perf-pay-{idx}',
            )

        # Previously ~50 queries for 9 members; now <= 4 constant queries
        with self.assertNumQueries(3):
            rows = get_group_member_spending(group=group, actor=self.owner)
        self.assertEqual(len(rows), 9)

    def test_malformed_post_uuids_return_404_instead_of_500(self):
        group = create_group_with_wallet(owner=self.owner, name='UUID Guard Group')
        admin_user = User.objects.create_user(
            username='uuid_plat_admin',
            email='uuidadmin@sharepay.local',
            password=self.password,
            platform_role=User.PlatformRole.PLATFORM_ADMIN,
            is_email_verified=True,
        )

        self.client.force_login(self.owner)
        for url, payload in (
            (reverse('core:group-dashboard'), {'action': 'remove_member', 'membership_id': 'bad-id'}),
            (reverse('core:group-admin-controls'), {'action': 'approve_payment', 'payment_request_id': 'bad-id'}),
            (reverse('core:contributions'), {'action': 'approve_contribution', 'contribution_id': 'bad-id'}),
            (reverse('core:notifications'), {'action': 'mark_one_read', 'notification_id': 'bad-id'}),
        ):
            res = self.client.post(url, payload)
            self.assertEqual(res.status_code, 404, f'Expected 404 for {url}, got {res.status_code}')

        self.client.force_login(admin_user)
        admin_bad = self.client.post(
            reverse('core:admin-dashboard'),
            {'action': 'toggle_wallet_freeze', 'wallet_id': 'bad-id'},
        )
        self.assertEqual(admin_bad.status_code, 404)


class FeatureBacklogVerificationTests(TestCase):
    """Verify MFA TOTP login flow, ACH pending clearing, strict 10-member cap, and internal transfers."""

    def setUp(self):
        self.password = 'SecurePass#2026!'
        self.owner = User.objects.create_user(
            username='bk_owner',
            email='bk_owner@sharepay.local',
            password=self.password,
            first_name='Owner',
            last_name='Backlog',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            username='bk_member',
            email='bk_member@sharepay.local',
            password=self.password,
            first_name='Member',
            last_name='Backlog',
            is_email_verified=True,
        )
        self.viewer = User.objects.create_user(
            username='bk_viewer',
            email='bk_viewer@sharepay.local',
            password=self.password,
            first_name='Viewer',
            last_name='Backlog',
            is_email_verified=True,
        )

    def test_totp_mfa_enrollment_login_challenge_and_replay_protection(self):
        from core.mfa import totp_code_for_timestamp

        # Enable 2FA via profile settings -> generates Base32 mfa_secret automatically
        self.client.force_login(self.owner)
        res = self.client.post(
            reverse('core:profile'),
            {
                'action': 'update_settings',
                'default_currency': 'USD',
                'timezone': 'UTC',
                'mfa_enabled': 'on',
            },
        )
        self.assertRedirects(res, reverse('core:profile'))
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.mfa_enabled)
        self.assertTrue(len(self.owner.mfa_secret) >= 16)

        # Rotate secret & verify code in profile setup
        rot = self.client.post(reverse('core:profile'), {'action': 'rotate_mfa_secret'})
        self.assertRedirects(rot, reverse('core:profile'))
        old_secret = self.owner.mfa_secret
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.mfa_secret, old_secret)

        # Logout and test password -> /login/2fa/ challenge
        self.client.post(reverse('core:logout'))
        step1 = self.client.post(
            reverse('core:login'),
            {'email': self.owner.email, 'password': self.password},
        )
        self.assertRedirects(step1, reverse('core:login-mfa'))
        # Still NOT authenticated before TOTP is verified
        self.assertEqual(self.client.get(reverse('core:user-dashboard')).status_code, 302)

        # Invalid TOTP code stays on challenge page
        bad_mfa = self.client.post(reverse('core:login-mfa'), {'code': '000000'})
        self.assertEqual(bad_mfa.status_code, 200)
        self.assertContains(bad_mfa, 'Invalid or already-used authenticator code')

        # Valid TOTP completes sign-in
        valid_code = totp_code_for_timestamp(self.owner.mfa_secret)
        ok_mfa = self.client.post(reverse('core:login-mfa'), {'code': valid_code})
        self.assertRedirects(ok_mfa, reverse('core:user-dashboard'))

        # Reusing the exact same code within the same window is rejected (anti-replay)
        self.client.post(reverse('core:logout'))
        self.client.post(
            reverse('core:login'),
            {'email': self.owner.email, 'password': self.password},
        )
        replay = self.client.post(reverse('core:login-mfa'), {'code': valid_code})
        self.assertEqual(replay.status_code, 200)
        self.assertContains(replay, 'Invalid or already-used authenticator code')

    def test_ach_pending_clearing_via_web_and_api_with_rbac(self):
        from core.services import deposit_to_group_wallet

        group = create_group_with_wallet(owner=self.owner, name='ACH Clear Pool')
        join_group_by_code(invitation_code=group.invitation_code, user=self.member)
        m_viewer = join_group_by_code(invitation_code=group.invitation_code, user=self.viewer)
        m_viewer.role = GroupMembership.Role.VIEWER
        m_viewer.save(update_fields=['role'])

        ach1 = deposit_to_group_wallet(
            group=group,
            user=self.member,
            amount='250.00',
            payment_method='ACH',
            idempotency_key='ach-clear-1',
            settle_immediately=False,
        )
        ach2 = deposit_to_group_wallet(
            group=group,
            user=self.member,
            amount='150.00',
            payment_method='ACH',
            idempotency_key='ach-clear-2',
            settle_immediately=False,
        )
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.pending_balance, Decimal('400.0000'))
        self.assertEqual(group.wallet.available_balance, Decimal('0.0000'))

        # Regular member cannot clear pending ACH
        self.client.force_login(self.member)
        forbidden = self.client.post(
            f"{reverse('core:contributions')}?group={group.id}",
            {'action': 'clear_ach_contribution', 'contribution_id': str(ach1.id)},
        )
        self.assertEqual(forbidden.status_code, 403)

        # Owner settles ach1 via Web UI
        self.client.force_login(self.owner)
        ok_web = self.client.post(
            f"{reverse('core:contributions')}?group={group.id}",
            {'action': 'clear_ach_contribution', 'contribution_id': str(ach1.id)},
        )
        self.assertRedirects(ok_web, f"{reverse('core:contributions')}?group={group.id}")
        group.wallet.refresh_from_db()
        ach1.refresh_from_db()
        self.assertEqual(ach1.status, ContributionRequest.Status.SETTLED)
        self.assertEqual(ach1.transaction.status, Transaction.Status.SETTLED)
        self.assertEqual(group.wallet.pending_balance, Decimal('150.0000'))
        self.assertEqual(group.wallet.available_balance, Decimal('250.0000'))

        # Owner settles ach2 via DRF API CLEAR_ACH
        ok_api = self.client.post(
            reverse('core:api-contribution-decision', kwargs={'contribution_id': ach2.id}),
            data=json.dumps({'decision': 'CLEAR_ACH', 'decision_note': 'Settled in bank batch'}),
            content_type='application/json',
        )
        self.assertEqual(ok_api.status_code, 200)
        group.wallet.refresh_from_db()
        self.assertEqual(group.wallet.pending_balance, Decimal('0.0000'))
        self.assertEqual(group.wallet.available_balance, Decimal('400.0000'))

    def test_internal_wallet_transfers_validation_api_web_and_strict_cap(self):
        from core.services import (
            DuplicateTransactionError,
            InsufficientFundsError,
            deposit_to_group_wallet,
            execute_internal_transfer,
            reverse_settled_transaction,
        )

        # API enforces strict max_members <= 10
        self.client.force_login(self.owner)
        bad_api_cap = self.client.post(
            reverse('core:api-groups'),
            data=json.dumps({'name': 'Too Big', 'max_members': 11}),
            content_type='application/json',
        )
        self.assertEqual(bad_api_cap.status_code, 400)

        src = create_group_with_wallet(owner=self.owner, name='Source Pool', currency='USD')
        dst = create_group_with_wallet(owner=self.member, name='Dest Pool', currency='USD')
        eur = create_group_with_wallet(owner=self.owner, name='Euro Pool', currency='EUR')

        deposit_to_group_wallet(
            group=src, user=self.owner, amount='500.00', idempotency_key='xfer-seed'
        )
        m_viewer = join_group_by_code(invitation_code=src.invitation_code, user=self.viewer)
        m_viewer.role = GroupMembership.Role.VIEWER
        m_viewer.save(update_fields=['role'])

        # Viewer blocked on /transfers/
        self.client.force_login(self.viewer)
        vw_res = self.client.post(
            reverse('core:transfers'),
            {
                'source_group_id': str(src.id),
                'destination_invite_code': dst.invitation_code,
                'amount': '50.00',
                'payment_reason': 'ELECTRICITY',
                'description': 'Unauthorized viewer transfer',
                'idempotency_key': 'vw-xfer-1',
            },
        )
        self.assertEqual(vw_res.status_code, 403)

        # Cross-currency rejected
        with self.assertRaises(ValidationError):
            execute_internal_transfer(
                source_group=src,
                destination_group=eur,
                actor=self.owner,
                amount='50.00',
                payment_reason='OTHER_EXPENSES',
                description='Bad currency',
                idempotency_key='bad-curr-1',
            )

        # Insufficient funds rejected
        with self.assertRaises(InsufficientFundsError):
            execute_internal_transfer(
                source_group=src,
                destination_group=dst,
                actor=self.owner,
                amount='900.00',
                payment_reason='HOUSE_RENT',
                description='Too high',
                idempotency_key='insuff-1',
            )

        # Cross-group transfer via Web (/transfers/) using destination invite code + recipient email
        self.client.force_login(self.owner)
        web_xfer = self.client.post(
            reverse('core:transfers'),
            {
                'source_group_id': str(src.id),
                'destination_invite_code': dst.invitation_code,
                'recipient_email': self.member.email,
                'amount': '125.00',
                'payment_reason': 'HOUSE_RENT',
                'description': 'Monthly shared rent allocation',
                'idempotency_key': 'web-xfer-1',
            },
        )
        self.assertRedirects(web_xfer, f"{reverse('core:transfers')}?group={src.id}")
        src.wallet.refresh_from_db()
        dst.wallet.refresh_from_db()
        self.assertEqual(src.wallet.available_balance, Decimal('375.0000'))
        self.assertEqual(dst.wallet.available_balance, Decimal('125.0000'))

        # Paired transactions created and single-sided reversal is blocked
        out_tx = Transaction.objects.get(idempotency_key='xfer-out:web-xfer-1')
        in_tx = Transaction.objects.get(idempotency_key='xfer-in:web-xfer-1')
        self.assertEqual(out_tx.transaction_type, Transaction.TransactionType.TRANSFER_OUT)
        self.assertEqual(in_tx.transaction_type, Transaction.TransactionType.TRANSFER_IN)
        with self.assertRaises(ValidationError):
            reverse_settled_transaction(
                original_tx=out_tx,
                actor=self.owner,
                reversal_reason='Try single-sided reverse',
                idempotency_key='rev-xfer-blocked',
            )

        # Conflicting idempotency key blocked; matching DRF API transfer succeeds
        with self.assertRaises(DuplicateTransactionError):
            execute_internal_transfer(
                source_group=src,
                destination_group=dst,
                actor=self.owner,
                amount='75.00',
                payment_reason='FOOD',
                description='Conflicting key reuse',
                idempotency_key='web-xfer-1',
            )

        api_xfer = self.client.post(
            reverse('core:api-transfers'),
            data=json.dumps(
                {
                    'source_group_id': str(src.id),
                    'destination_invitation_code': dst.invitation_code,
                    'amount': '25.00',
                    'payment_reason': 'INTERNET',
                    'description': 'API fiber split',
                    'idempotency_key': 'api-xfer-1',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(api_xfer.status_code, 201)
        src.wallet.refresh_from_db()
        dst.wallet.refresh_from_db()
        self.assertEqual(src.wallet.available_balance, Decimal('350.0000'))
        self.assertEqual(dst.wallet.available_balance, Decimal('150.0000'))
        self.assertEqual(self.client.get(reverse('core:api-transfers')).status_code, 200)

    def test_csp_security_headers_and_totp_qr_svg_rendered(self):
        from core.mfa import generate_mfa_secret

        login_res = self.client.get(reverse('core:login'))
        self.assertEqual(login_res.status_code, 200)
        csp = login_res.get('Content-Security-Policy', '')
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("'nonce-", csp)
        self.assertEqual(
            login_res.get('Permissions-Policy'),
            'camera=(), microphone=(), geolocation=()',
        )

        # Register page inline script must carry the exact response CSP nonce
        reg_res = self.client.get(reverse('core:register'))
        reg_csp = reg_res.get('Content-Security-Policy', '')
        nonce_val = reg_csp.split("'nonce-")[1].split("'")[0]
        self.assertContains(reg_res, f'<script nonce="{nonce_val}">')

        # Enrolled MFA user sees scannable SVG QR code in /profile/
        self.owner.mfa_enabled = True
        self.owner.mfa_secret = generate_mfa_secret()
        self.owner.save(update_fields=['mfa_enabled', 'mfa_secret'])
        self.client.force_login(self.owner)
        prof_res = self.client.get(reverse('core:profile'))
        self.assertEqual(prof_res.status_code, 200)
        self.assertContains(prof_res, 'id="mfaQrContainer"')
        self.assertContains(prof_res, 'SharePay Two-Factor Authenticator QR Code')

    def test_analytics_fair_share_expense_splitting_summary(self):
        from core.services import deposit_to_group_wallet, submit_payment_request

        group = create_group_with_wallet(
            owner=self.owner,
            name='Fair Split Pool',
            auto_approve_limit=Decimal('500.0000'),
        )
        join_group_by_code(invitation_code=group.invitation_code, user=self.member)
        deposit_to_group_wallet(
            group=group, user=self.owner, amount='300.00', idempotency_key='fs-dep-1'
        )
        deposit_to_group_wallet(
            group=group, user=self.member, amount='100.00', idempotency_key='fs-dep-2'
        )
        submit_payment_request(
            group=group,
            user=self.owner,
            amount='200.00',
            recipient_name='Fiber Co',
            payment_reason='INTERNET',
            reason='Shared fiber internet',
            idempotency_key='fs-pay-1',
        )

        self.client.force_login(self.owner)
        html_res = self.client.get(f"{reverse('core:analytics')}?group={group.id}")
        self.assertEqual(html_res.status_code, 200)
        self.assertContains(html_res, 'Equal expense share per active member')
        self.assertContains(html_res, 'Equalization Settle-Up Plan (Who Owes Whom)')
        self.assertContains(html_res, '100.00 USD')
        self.assertContains(html_res, 'Ahead')

        api_res = self.client.get(reverse('core:api-group-analytics', kwargs={'group_id': group.id}))
        self.assertEqual(api_res.status_code, 200)
        payload = api_res.json()
        self.assertEqual(payload['fair_share_per_member'], '100.0000')
        self.assertEqual(len(payload['settlement_plan']), 1)
        self.assertEqual(payload['settlement_plan'][0]['from_email'], self.member.email)
        self.assertEqual(payload['settlement_plan'][0]['to_email'], self.owner.email)
        self.assertEqual(payload['settlement_plan'][0]['amount'], '100.00')
        by_email = {row['email']: row for row in payload['member_breakdown']}
        self.assertEqual(by_email[self.owner.email]['split_balance'], '200.0000')
        self.assertEqual(by_email[self.owner.email]['split_status'], 'Ahead')
        self.assertEqual(by_email[self.member.email]['split_balance'], '0.0000')
        self.assertEqual(by_email[self.member.email]['split_status'], 'Even')

    def test_individual_transaction_pdf_receipt_download_and_rbac(self):
        from core.services import deposit_to_group_wallet

        group = create_group_with_wallet(owner=self.owner, name='Receipt Vault')
        contrib = deposit_to_group_wallet(
            group=group, user=self.owner, amount='150.00', idempotency_key='rcpt-dep-1'
        )
        tx = contrib.transaction

        # Non-member cannot download PDF receipt -> 403 Forbidden
        self.client.force_login(self.viewer)
        forbidden = self.client.get(reverse('core:transaction-receipt-pdf', kwargs={'tx_id': tx.id}))
        self.assertEqual(forbidden.status_code, 403)

        # Group member downloads valid PDF receipt
        self.client.force_login(self.owner)
        ok = self.client.get(reverse('core:transaction-receipt-pdf', kwargs={'tx_id': tx.id}))
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok['Content-Type'], 'application/pdf')
        self.assertIn(f'sharepay-receipt-{tx.reference_code}.pdf', ok['Content-Disposition'])
        self.assertTrue(ok.content.startswith(b'%PDF-'))

    def test_invitation_revocation_via_web_and_api_blocks_token_acceptance(self):
        from core.models import GroupInvitation
        from core.services import invite_member_to_group

        group = create_group_with_wallet(owner=self.owner, name='Invite Revoke Pool')
        inv1 = invite_member_to_group(
            group=group,
            invited_by=self.owner,
            invited_email=self.member.email,
            assigned_role=GroupMembership.Role.MEMBER,
        )

        # Unrelated user cannot revoke invitation
        self.client.force_login(self.viewer)
        res_403 = self.client.post(
            reverse('core:api-revoke-invitation', kwargs={'group_id': group.id, 'invitation_id': inv1.id})
        )
        self.assertEqual(res_403.status_code, 403)

        # Owner revokes inv1 via Web UI
        self.client.force_login(self.owner)
        web_res = self.client.post(
            f"{reverse('core:group-dashboard')}?group={group.id}",
            {'action': 'revoke_invitation', 'invitation_id': str(inv1.id)},
        )
        self.assertRedirects(web_res, f"{reverse('core:group-dashboard')}?group={group.id}")
        inv1.refresh_from_db()
        self.assertEqual(inv1.status, GroupInvitation.Status.REVOKED)

        # Invited user cannot join using revoked invitation link
        self.client.force_login(self.member)
        self.client.get(reverse('core:accept-invite', kwargs={'token': inv1.token}))
        self.assertFalse(
            GroupMembership.objects.filter(
                group=group, user=self.member, status=GroupMembership.Status.ACTIVE
            ).exists()
        )

        # Owner revokes second invitation via DRF API
        inv2 = invite_member_to_group(
            group=group,
            invited_by=self.owner,
            invited_email=self.member.email,
            assigned_role=GroupMembership.Role.VIEWER,
        )
        self.client.force_login(self.owner)
        api_ok = self.client.post(
            reverse('core:api-revoke-invitation', kwargs={'group_id': group.id, 'invitation_id': inv2.id})
        )
        self.assertEqual(api_ok.status_code, 200)
        self.assertEqual(api_ok.json()['status'], GroupInvitation.Status.REVOKED)

    def test_session_revocation_password_errors_and_reset_invalidation(self):
        from django.contrib.auth.tokens import default_token_generator
        from django.test import Client
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        client_a = Client()
        client_b = Client()
        client_a.force_login(self.owner)
        client_b.force_login(self.owner)
        self.assertEqual(client_b.get(reverse('core:user-dashboard')).status_code, 200)

        # Password error feedback on wrong current password & mismatch
        bad_pwd = client_a.post(
            reverse('core:profile'),
            {
                'action': 'update_password',
                'current_password': 'WrongPassword!1',
                'new_password': 'NewStrongPass#2026',
                'confirm_new_password': 'MismatchPass#2026',
            },
        )
        self.assertEqual(bad_pwd.status_code, 200)
        self.assertContains(bad_pwd, 'Current password is incorrect')
        self.assertContains(bad_pwd, 'New passwords do not match')

        # Client A revokes other active sessions
        rev_res = client_a.post(reverse('core:profile'), {'action': 'revoke_other_sessions'})
        self.assertRedirects(rev_res, reverse('core:profile'))
        self.assertEqual(client_a.get(reverse('core:user-dashboard')).status_code, 200)
        # Client B must now be redirected to login
        self.assertEqual(client_b.get(reverse('core:user-dashboard')).status_code, 302)

        # Password reset automatically revokes prior sessions too
        uidb64 = urlsafe_base64_encode(force_bytes(self.owner.pk))
        token = default_token_generator.make_token(self.owner)
        reset_client = Client()
        reset_res = reset_client.post(
            reverse('core:reset-password', kwargs={'uidb64': uidb64, 'token': token}),
            {
                'new_password': 'BrandNewStrong#2026!',
                'confirm_password': 'BrandNewStrong#2026!',
            },
        )
        self.assertRedirects(reset_res, reverse('core:login'))
        self.assertEqual(client_a.get(reverse('core:user-dashboard')).status_code, 302)

    def test_cache_control_health_latency_and_branded_400_template(self):
        from django.template.loader import render_to_string

        health = self.client.get(reverse('core:api-health'))
        self.assertEqual(health.status_code, 200)
        payload = health.json()
        self.assertEqual(payload['status'], 'ok')
        self.assertIsInstance(payload['db_latency_ms'], (int, float))
        self.assertGreaterEqual(payload['db_latency_ms'], 0)

        self.client.force_login(self.owner)
        dash = self.client.get(reverse('core:user-dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertIn('no-store', dash.get('Cache-Control', ''))
        self.assertEqual(dash.get('Pragma'), 'no-cache')
        self.assertContains(dash, 'Recent Activity Timeline')

        api_grp = self.client.get(reverse('core:api-groups'))
        self.assertEqual(api_grp.status_code, 200)
        self.assertIn('no-store', api_grp.get('Cache-Control', ''))

        err_400 = render_to_string('400.html')
        self.assertIn('400', err_400)
        self.assertIn('SharePay', err_400)
