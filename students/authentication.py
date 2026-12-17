from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.contrib.auth.models import AnonymousUser

# Browsers cannot set an Authorization header on a WebSocket handshake, so the
# access token is offered as a subprotocol:
# ``Sec-WebSocket-Protocol: access_token, <access JWT>``. The server must echo
# one of the offered subprotocols on accept, so consumers select this marker.
TOKEN_SUBPROTOCOL = 'access_token'


@database_sync_to_async
def get_user_from_token(raw_token):
    from django.contrib.auth import get_user_model
    from rest_framework_simplejwt.exceptions import TokenError
    from rest_framework_simplejwt.tokens import AccessToken

    from users.utils.security_cache import AuthBackendUnavailable
    from users.utils.sessions import is_access_token_revoked, is_session_revoked
    from users.utils.two_factor import requires_2fa

    user_model = get_user_model()
    try:
        token = AccessToken(raw_token)
        user = user_model.objects.get(pk=token['user_id'])
    except (TokenError, KeyError, user_model.DoesNotExist):
        return AnonymousUser()
    if not user.is_active:
        return AnonymousUser()
    # Mirror the HTTP backend: a token minted before a logout, password reset
    # or 2FA change carries a stale token_version and must stop working.
    if token.get('token_version', 0) != getattr(user, 'token_version', 0):
        return AnonymousUser()
    # Logout records the exact access token's jti, and the login session's sid,
    # in the security cache; the WebSocket path must honour both revocations
    # like the HTTP backend does, so a sibling access token of a logged-out
    # session cannot open a socket either. On a cache outage the revocation
    # state is unknowable, so reject the handshake cleanly (the HTTP path
    # answers 503) instead of raising out of the middleware.
    try:
        revoked = is_access_token_revoked(token.get('jti')) or is_session_revoked(
            token.get('sid')
        )
    except AuthBackendUnavailable:
        return AnonymousUser()
    if revoked:
        return AnonymousUser()
    # Mirror TwoFactorVerified: accounts with 2FA enabled need the per-login
    # ``2fa`` claim set by the challenge endpoint.
    if requires_2fa(user) and token.get('2fa') is not True:
        return AnonymousUser()
    return user


class JWTAuthMiddleware(BaseMiddleware):
    """Authenticate WebSocket connections from the access token.

    Preferred transport is the ``access_token`` subprotocol (browser
    settable). The legacy ``?token=<access JWT>`` query parameter is still
    accepted for older clients, but proxies and access logs may record it.
    """

    async def __call__(self, scope, receive, send):
        scope = dict(scope)
        raw_token = self.get_subprotocol_token(scope)
        if raw_token:
            # Only echoed by consumers when the handshake is accepted.
            scope['ws_token_subprotocol'] = TOKEN_SUBPROTOCOL
        else:
            raw_token = self.get_query_token(scope)
        scope['user'] = (
            await get_user_from_token(raw_token) if raw_token else AnonymousUser()
        )
        return await super().__call__(scope, receive, send)

    @staticmethod
    def get_subprotocol_token(scope):
        subprotocols = scope.get('subprotocols') or []
        for index, value in enumerate(subprotocols):
            if value == TOKEN_SUBPROTOCOL and index + 1 < len(subprotocols):
                return subprotocols[index + 1]
        return None

    @staticmethod
    def get_query_token(scope):
        query_string = scope.get('query_string', b'')
        if isinstance(query_string, bytes):
            query_string = query_string.decode('utf-8', errors='ignore')
        return parse_qs(query_string).get('token', [None])[0]
