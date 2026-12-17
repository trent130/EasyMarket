"""JWT/session revocation helpers."""
import math

from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from ..models import UserSession
from .security_cache import security_cache, security_cache_operation

# Access tokens are stateless, so logout records the presented token's jti
# here for its remaining lifetime. Only that token is affected: the user's
# other sessions keep working.
ACCESS_REVOKED_PREFIX = 'auth-access-revoked:'

# Access tokens carry the id of the tracked session they were minted for (the
# ``sid`` claim, copied from the refresh token), so terminating a session
# revokes every one of them at once - including tokens minted by a refresh
# that races the termination, and after refresh-token rotation.
SESSION_REVOKED_PREFIX = 'auth-session-revoked:'
# The entry must outlive the longest-lived access token that can carry the
# sid: one may have been minted just before the session was terminated.
SESSION_REVOCATION_MARGIN = 60

# A refresh token is single use: the jti is claimed atomically before the
# rotation so concurrent exchanges of the same token cannot all pass the
# blacklist check.
REFRESH_CLAIM_PREFIX = 'auth-refresh-claimed:'


def _session_revocation_ttl():
    return int(jwt_settings.ACCESS_TOKEN_LIFETIME.total_seconds()) + SESSION_REVOCATION_MARGIN


def _seconds_until(exp):
    """Remaining lifetime of an ``exp`` epoch claim (0 when missing/past).

    Rounds up: truncating would drop a token with less than a second left and
    could let the cache entry expire up to a second before the token does.
    """
    if not exp:
        return 0
    return max(0, math.ceil(exp - timezone.now().timestamp()))


def revoke_access_token(token):
    """Reject ``token`` (a validated access token) until it expires.

    Raises ``AuthBackendUnavailable`` when the security cache is down: an
    unrecorded revocation would leave the token valid, so the request fails
    closed instead.
    """
    if token is None:
        return
    jti = token.get('jti')
    ttl = _seconds_until(token.get('exp'))
    if not jti or ttl <= 0:
        return
    with security_cache_operation():
        security_cache().set(f'{ACCESS_REVOKED_PREFIX}{jti}', True, ttl)


def is_access_token_revoked(jti):
    """Whether ``jti`` was revoked by logout.

    Fails closed (``AuthBackendUnavailable``) when the cache is unreachable:
    "unknown" must not be treated as "not revoked".
    """
    if not jti:
        return False
    with security_cache_operation():
        return bool(security_cache().get(f'{ACCESS_REVOKED_PREFIX}{jti}'))


def revoke_session_access(sid):
    """Reject every access token of session ``sid`` until they all expire."""
    if not sid:
        return
    with security_cache_operation():
        security_cache().set(
            f'{SESSION_REVOKED_PREFIX}{sid}', True, _session_revocation_ttl()
        )


def is_session_revoked(sid):
    """Whether session ``sid`` was terminated.

    Fails closed (``AuthBackendUnavailable``) when the cache is unreachable,
    for the same reason as ``is_access_token_revoked``.
    """
    if not sid:
        return False
    with security_cache_operation():
        return bool(security_cache().get(f'{SESSION_REVOKED_PREFIX}{sid}'))


def blacklist_jti(jti):
    """Blacklist the outstanding refresh token with ``jti`` (if tracked)."""
    if not jti:
        return
    for token in OutstandingToken.objects.filter(jti=jti):
        BlacklistedToken.objects.get_or_create(token=token)


def claim_refresh_jti(jti, exp):
    """Atomically claim a refresh token's ``jti`` for its single redemption.

    Returns ``True`` for the one request allowed to exchange ``jti`` and
    ``False`` when it was already redeemed. ``exp`` is the old token's expiry
    epoch claim: the entry must outlive the token it guards.

    ``cache.add`` is a single atomic operation (locmem lock / Redis SETNX).
    The durable record of the redemption is the winner's ``BlacklistedToken``
    row; the claim only closes the window between the blacklist check and
    that write, so an evicted entry is harmless once the winner has
    committed. Raises ``AuthBackendUnavailable`` (503) when the cache is down,
    like the other single-use guards.
    """
    ttl = _seconds_until(exp)
    if not jti or ttl <= 0:
        return False
    with security_cache_operation():
        return bool(
            security_cache().add(f'{REFRESH_CLAIM_PREFIX}{jti}', True, ttl)
        )


def blacklist_user_tokens(user, exclude_jti=None):
    """Blacklist every outstanding refresh token of ``user`` but ``exclude_jti``.

    Defence in depth for "terminate all other sessions": a refresh token that
    was never recorded as a ``UserSession`` (e.g. a future issuance path that
    forgets to record one) is still revoked.
    """
    tokens = OutstandingToken.objects.filter(user=user)
    if exclude_jti:
        tokens = tokens.exclude(jti=exclude_jti)
    for token in tokens:
        BlacklistedToken.objects.get_or_create(token=token)


def revoke_user_tokens(user, keep_jti=None, bump_version=True):
    """Revoke a user's JWTs and mark their sessions inactive.

    ``keep_jti`` exempts one refresh token (e.g. the caller's current
    session). ``bump_version`` invalidates every already-issued access token
    by incrementing ``token_version``, which is checked at authentication.
    """
    tokens = OutstandingToken.objects.filter(user=user)
    sessions = UserSession.objects.filter(user=user, is_active=True)
    if keep_jti and not (
        tokens.filter(jti=keep_jti).exists() or sessions.filter(jti=keep_jti).exists()
    ):
        # Never let an unknown/forged header stop the revocation.
        keep_jti = None
        bump_version = True
    if keep_jti:
        tokens = tokens.exclude(jti=keep_jti)
        sessions = sessions.exclude(jti=keep_jti)
    for token in tokens:
        BlacklistedToken.objects.get_or_create(token=token)
    sessions.update(is_active=False)
    if bump_version:
        user.token_version = (user.token_version or 0) + 1
        user.save(update_fields=['token_version'])
