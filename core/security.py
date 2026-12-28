from functools import wraps

from django.core.cache import cache
from django.http import HttpResponse

from .models import AuditLog


def get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR') or '0.0.0.0'


def rate_limit_post(scope, limit=25, window_seconds=60):
    """
    Fixed-window rate limiter on POST requests backed by Django cache.
    Returns HTTP 429 Too Many Requests and writes an AuditLog security entry when exceeded.
    """

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if request.method == 'POST':
                actor_key = (
                    f'user:{request.user.pk}'
                    if getattr(request, 'user', None) and request.user.is_authenticated
                    else f'ip:{get_client_ip(request)}'
                )
                cache_key = f'rl:{scope}:{actor_key}'
                current = cache.get(cache_key)
                if current is None:
                    cache.set(cache_key, 1, timeout=window_seconds)
                    count = 1
                else:
                    try:
                        count = cache.incr(cache_key)
                    except ValueError:
                        cache.set(cache_key, 1, timeout=window_seconds)
                        count = 1

                if count > limit:
                    actor = (
                        request.user
                        if getattr(request, 'user', None) and request.user.is_authenticated
                        else None
                    )
                    AuditLog.objects.create(
                        actor=actor,
                        action='RATE_LIMIT_EXCEEDED',
                        target_model='SecurityPolicy',
                        target_id=scope,
                        after_state={'scope': scope, 'count': count, 'limit': limit},
                        ip_address=get_client_ip(request),
                    )
                    return HttpResponse(
                        'Rate limit exceeded. Please wait before retrying this request.',
                        status=429,
                    )
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator
