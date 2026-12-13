"""Cache access for auth-critical state (lockout, 2FA challenges).

The ``security`` cache alias is deliberately *not* configured with
django-redis ``IGNORE_EXCEPTIONS``: when it is unreachable, authentication
must fail closed with a 503 instead of treating "no failures recorded" as
truth. Best-effort caches keep using the ``default`` alias.

Policy and trade-offs: docs/operations.md ("Redis outage").
"""
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import cache, caches


class AuthBackendUnavailable(Exception):
    """Auth state could not be read or written because the cache is down."""


def security_cache():
    """Return the auth-critical cache (the 'security' alias when configured)."""
    if 'security' in settings.CACHES:
        return caches['security']
    return cache


@contextmanager
def security_cache_operation():
    """Translate any cache error into ``AuthBackendUnavailable`` (HTTP 503).

    The catch is intentionally broad: a Redis error, a socket error and a
    timeout all mean the same thing here - we cannot know whether the account
    is locked or a challenge was already redeemed - so the request must be
    refused rather than allowed as if the state were clean.
    """
    try:
        yield
    except AuthBackendUnavailable:
        raise
    except Exception as exc:
        raise AuthBackendUnavailable(
            'Authentication is temporarily unavailable'
        ) from exc
