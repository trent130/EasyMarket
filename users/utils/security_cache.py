"""Cache access for auth-critical state (lockout, 2FA challenges).

The ``security`` cache alias is deliberately *not* configured with
django-redis ``IGNORE_EXCEPTIONS``: when it is unreachable, authentication
must fail closed with a 503 instead of treating "no failures recorded" as
truth. Best-effort caches keep using the ``default`` alias.

Policy and trade-offs: docs/operations.md ("Redis outage").
"""
from contextlib import contextmanager

from django.core.cache import caches
from django.core.cache.backends.base import InvalidCacheBackendError

try:  # Only importable when the Redis cache backend is installed.
    from django_redis.exceptions import ConnectionInterrupted
except ImportError:  # pragma: no cover
    ConnectionInterrupted = None

try:  # redis is a dependency of django-redis.
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover
    RedisError = None

# Errors that mean "the cache backend is unreachable or misconfigured".
# OSError covers socket errors, builtin ConnectionError and TimeoutError.
# Anything else (AttributeError, TypeError, ...) is a programming error and
# must surface as a 500 instead of being disguised as a 503.
_CACHE_ERRORS = tuple(
    error
    for error in (ConnectionInterrupted, RedisError, InvalidCacheBackendError, OSError)
    if error is not None
)


class AuthBackendUnavailable(Exception):
    """Auth state could not be read or written because the cache is down."""


def security_cache():
    """Return the auth-critical cache.

    There is deliberately no fallback to the best-effort ``default`` alias: it
    is configured with ``IGNORE_EXCEPTIONS``, so a Redis outage there would
    look like "no failures recorded" and quietly disable the lockout. A
    missing alias raises inside ``security_cache_operation`` and therefore
    becomes a 503 too.
    """
    return caches['security']


@contextmanager
def security_cache_operation():
    """Translate cache backend errors into ``AuthBackendUnavailable`` (503).

    A Redis error, a socket error and a timeout all mean the same thing here:
    we cannot know whether the account is locked or a challenge was already
    redeemed, so the request must be refused rather than allowed as if the
    state were clean.
    """
    try:
        yield
    except _CACHE_ERRORS as exc:
        raise AuthBackendUnavailable(
            'Authentication is temporarily unavailable'
        ) from exc
