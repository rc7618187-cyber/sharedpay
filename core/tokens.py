from django.contrib.auth.tokens import PasswordResetTokenGenerator


class EmailVerificationTokenGenerator(PasswordResetTokenGenerator):
    """Single-use token generator that invalidates once email is verified."""

    def _make_hash_value(self, user, timestamp):
        return f'{user.pk}{timestamp}{user.is_email_verified}{user.email}'


email_verification_token = EmailVerificationTokenGenerator()
