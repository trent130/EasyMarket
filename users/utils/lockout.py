"""Cache-backed account + IP lockout for authentication failures.

Uses Django's cache framework only, so it works with the default locmem
cache and with Redis when configured, and never touches Redis at import time.

NOTE: with LocMemCache the counters are per process. When the app runs with
more than one worker, configure a shared cache (e.g. Redis) or lockout and
challenge single-use are only enforced within a worker.
"""
from django.conf import settings

from .security_cache import security_cache, security_cache_operation

MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60  # seconds
LOCKOUT_DURATION = 15 * 60  # seconds


def client_ip(request):
    """Client IP, trusting X-Forwarded-For only behind configured proxies.

    ``TRUSTED_PROXY_COUNT`` (env ``TRUSTED_PROXY_COUNT``) is the number of
    reverse proxies in front of the app. With the default of 0 the header is
    ignored entirely and REMOTE_ADDR is used, so clients cannot spoof it.

    X-Forwarded-For is trusted by hop count alone: the rightmost N entries are
    assumed to have been appended by our own proxies, and everything to their
    left is client-controlled. That assumption only holds if (a) every proxy
    in the chain appends to the header and (b) the app is not directly
    reachable when the setting is > 0 - an exposed app would let a client send
    the whole chain. Bind the app to the proxy network (or keep the count at
    0) in any deployment that sets this.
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


def user_lockout_key(request, user_id):
    """Lockout key for an already-resolved account id.

    Every endpoint that locks an account (sign-in, token obtain, 2FA
    challenge) must use this so failures share one budget.
    """
    return lockout_key(request, f'user:{user_id}')


def account_lockout_key(request, identifier):
    """Lockout key that maps every identifier of one account to one bucket.

    A user can sign in with either the username or the email, so keying on the
    submitted string alone would give an attacker two independent attempt
    budgets per account. Resolve the identifier with the same lookup
    authentication uses (``users.authentication.resolve_identifier``) and key
    on the account's primary key instead; unknown identifiers fall back to the
    normalized string so they still share one bucket per spelling.

    Because both sides run the same query with the same tie-break and casing
    rules, the bucket always belongs to the account whose password is checked.
    """
    from users.authentication import normalize_identifier, resolve_identifier

    user = resolve_identifier(identifier)
    if user is not None:
        return user_lockout_key(request, user.pk)
    normalized = normalize_identifier(identifier).lower()
    return lockout_key(request, f'identifier:{normalized}')


def is_locked_out(key):
    # Fail closed: if the cache cannot be read, raise instead of assuming
    # the account is not locked (AuthBackendUnavailable -> HTTP 503).
    with security_cache_operation():
        return bool(security_cache().get(f'{key}:locked'))


def record_failure(key):
    """Count one failed attempt and lock the key once the limit is reached."""
    count_key = f'{key}:count'
    with security_cache_operation():
        try:
            count = security_cache().incr(count_key)
        except ValueError:
            security_cache().set(count_key, 1, FAILURE_WINDOW)
            count = 1
        if count >= MAX_FAILURES:
            security_cache().set(f'{key}:locked', True, LOCKOUT_DURATION)


def clear_failures(key):
    with security_cache_operation():
        security_cache().delete_many([f'{key}:count', f'{key}:locked'])
