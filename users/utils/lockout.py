"""Cache-backed account + IP lockout for authentication failures.

Uses Django's cache framework only, so it works with the default locmem
cache and with Redis when configured, and never touches Redis at import time.

NOTE: with LocMemCache the counters are per process. When the app runs with
more than one worker, configure a shared cache (e.g. Redis) or lockout and
challenge single-use are only enforced within a worker.
"""
from django.conf import settings
from django.core.cache import cache

MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60  # seconds
LOCKOUT_DURATION = 15 * 60  # seconds


def client_ip(request):
    """Client IP, trusting X-Forwarded-For only behind configured proxies.

    ``TRUSTED_PROXY_COUNT`` (env ``TRUSTED_PROXY_COUNT``) is the number of
    reverse proxies in front of the app. With the default of 0 the header is
    ignored entirely and REMOTE_ADDR is used, so clients cannot spoof it.
    """
    if request is None:
        return 'unknown'
    remote = request.META.get('REMOTE_ADDR') or ''
    trusted = int(getattr(settings, 'TRUSTED_PROXY_COUNT', 0) or 0)
    if trusted:
        forwarded = [
            part.strip()
            for part in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')
            if part.strip()
        ]
        if forwarded:
            # Rightmost entries were appended by our own proxies; the client
            # is the first hop we do not control.
            return forwarded[-min(trusted, len(forwarded))]
    return remote or 'unknown'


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
