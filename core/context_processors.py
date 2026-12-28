from .models import Notification


def unread_notifications(request):
    """Provide live unread notification count and latest 5 alerts to authenticated templates."""
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {
            'unread_notifications_count': 0,
            'recent_unread_notifications': [],
        }
    unread_qs = Notification.objects.filter(recipient=request.user, is_read=False)
    return {
        'unread_notifications_count': unread_qs.count(),
        'recent_unread_notifications': unread_qs.select_related('group').order_by('-created_at')[:5],
    }
