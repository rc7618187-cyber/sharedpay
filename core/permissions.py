from rest_framework import permissions, throttling


class IsVerifiedAuthenticated(permissions.BasePermission):
    """Require an active, authenticated user with verified email status."""

    message = 'Email verification and active authentication are required.'

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and getattr(user, 'is_email_verified', False)
        )


class FinancialRateThrottle(throttling.UserRateThrottle):
    """Stricter rate limit for money-moving and governance API endpoints."""

    scope = 'financial'


class AuthRateThrottle(throttling.AnonRateThrottle):
    """Rate limit for authentication-sensitive endpoints."""

    scope = 'auth'
