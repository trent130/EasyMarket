"""Cache-backed account + IP lockout for authentication failures.

Uses Django's cache framework only, so it works with the default locmem
cache and with Redis when configured, and never touches Redis at import time.
"""
from django.core.cache import cache

MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60  # seconds
LOCKOUT_DURATION = 15 * 60  # seconds


def client_ip(request):
    """Best-effort client IP, honouring a single X-Forwarded-For hop."""
    if request is None:
        return 'unknown'
    ip = request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or ''
    if ',' in ip:
        ip = ip.split(',')[0].strip()
    return ip or 'unknown'


def lockout_key(request, identifier):
    """Build the cache key scoping failures to one IP + account identifier."""
    return f"auth-lockout:{client_ip(request)}:{(identifier or '').strip().lower()}"


def is_locked_out(key):
    return bool(cache.get(f'{key}:locked'))


def record_failure(key):
    """Count one failed attempt and lock the key once the limit is reached."""
    count_key = f'{key}:count'
    try:
        count = cache.incr(count_key)
    except ValueError:
        cache.set(count_key, 1, FAILURE_WINDOW)
        count = 1
    if count >= MAX_FAILURES:
        cache.set(f'{key}:locked', True, LOCKOUT_DURATION)


def clear_failures(key):
    cache.delete_many([f'{key}:count', f'{key}:locked'])
