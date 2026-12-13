"""JWT/session revocation helpers."""
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from ..models import UserSession


def blacklist_jti(jti):
    """Blacklist the outstanding refresh token with ``jti`` (if tracked)."""
    if not jti:
        return
    for token in OutstandingToken.objects.filter(jti=jti):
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
