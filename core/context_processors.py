from .models import GroupMembership, Notification


def unread_notifications(request):
    """Provide live unread notification badge and admin navigation visibility for authenticated views."""
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {
            'unread_notifications_count': 0,
            'has_group_admin_role': False,
        }
    return {
        'unread_notifications_count': Notification.objects.filter(
            recipient=request.user, is_read=False
        ).count(),
        'has_group_admin_role': GroupMembership.objects.filter(
            user=request.user,
            status=GroupMembership.Status.ACTIVE,
            role__in=[GroupMembership.Role.OWNER, GroupMembership.Role.ADMIN],
        ).exists(),
    }
