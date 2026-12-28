import os
import uuid

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import AuditLog, User, UserProfile


class Command(BaseCommand):
    help = 'Ensure the default SharePay admin account exists and is verified.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--reset-password',
            action='store_true',
            help='Reset the password to DEFAULT_ADMIN_PASSWORD even if the user already exists.',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        email = (os.getenv('DEFAULT_ADMIN_EMAIL') or 'admin@gmail.com').strip().lower()
        password = (os.getenv('DEFAULT_ADMIN_PASSWORD') or 'Admin@1234').strip()
        reset_password = options['reset_password']

        user = User.objects.filter(email__iexact=email).first()
        created = False

        if user is None:
            username = 'admin'
            if User.objects.filter(username=username).exists():
                username = f'admin_{uuid.uuid4().hex[:8]}'
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name='SharePay',
                last_name='Admin',
                platform_role=User.PlatformRole.PLATFORM_ADMIN,
                is_email_verified=True,
                is_staff=True,
                is_superuser=True,
                is_active=True,
            )
            created = True
        else:
            changed_fields = []
            if not user.is_email_verified:
                user.is_email_verified = True
                changed_fields.append('is_email_verified')
            if not user.is_active:
                user.is_active = True
                changed_fields.append('is_active')
            if not user.is_staff:
                user.is_staff = True
                changed_fields.append('is_staff')
            if not user.is_superuser:
                user.is_superuser = True
                changed_fields.append('is_superuser')
            if user.platform_role != User.PlatformRole.PLATFORM_ADMIN:
                user.platform_role = User.PlatformRole.PLATFORM_ADMIN
                changed_fields.append('platform_role')
            if reset_password:
                user.set_password(password)
                changed_fields.append('password')
            if changed_fields:
                user.save(update_fields=changed_fields + ['updated_at'])

        UserProfile.objects.get_or_create(
            user=user,
            defaults={
                'full_name': 'SharePay Admin',
                'kyc_status': UserProfile.KYCStatus.VERIFIED,
            },
        )

        if created:
            AuditLog.objects.create(
                actor=user,
                action='DEFAULT_ADMIN_SEEDED',
                target_model='User',
                target_id=str(user.id),
                after_state={'email': user.email, 'platform_role': user.platform_role},
            )
            self.stdout.write(self.style.SUCCESS(f'Created default admin: {user.email}'))
        else:
            self.stdout.write(self.style.SUCCESS(f'Verified existing default admin: {user.email}'))
