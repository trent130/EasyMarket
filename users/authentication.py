from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

from .permissions import TWO_FACTOR_EXEMPT_PREFIXES, TWO_FACTOR_REQUIRED
from .utils.sessions import is_access_token_revoked, is_session_revoked

CustomUser = get_user_model()


def normalize_identifier(identifier):
    """Coerce an untrusted identifier to the stripped string used for lookup.

    DRF trims string fields before authenticating, so the pre-auth lockout must
    trim too or a padded spelling would get its own bucket. Non-string values
    (arbitrary JSON) are stringified instead of crashing the request.
    """
    if identifier is None:
        return ''
    return str(identifier).strip()


def resolve_identifier(identifier):
    """Resolve a username-or-email identifier to the one account it names.

    Usernames and emails live in two namespaces that can collide (one user's
    username equals another user's email), so the policy is deterministic:

    1. an exact email match wins - email is the ``USERNAME_FIELD`` and the
       only identifier accepted by the token and 2FA flows, so the account
       that can only sign in by email must never be shadowed;
    2. then an exact username match;
    3. then a case-insensitive match on either field, lowest primary key
       first.

    This is the single source of truth shared by password authentication and
    the pre-authentication lockout key, so failures are always counted against
    the account whose credentials ``authenticate`` checks, for any spelling.
    """
    identifier = normalize_identifier(identifier)
    if not identifier:
        return None
    user = CustomUser.objects.filter(email=identifier).first()
    if user is None:
        user = CustomUser.objects.filter(username=identifier).first()
    if user is None:
        user = CustomUser.objects.filter(
            Q(username__iexact=identifier) | Q(email__iexact=identifier)
        ).order_by('pk').first()
    return user


class EmailOrUsernameModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(CustomUser.USERNAME_FIELD)
        if username is None or password is None:
            return None
        user = resolve_identifier(username)
        if user is None:
            # Run the password hasher anyway so a missing account takes the
            # same time as a wrong password (prevents enumeration by timing).
            CustomUser().set_password(password)
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    def get_user(self, user_id):
        try:
            user = CustomUser.objects.get(pk=user_id)
            return user if self.user_can_authenticate(user) else None
        except CustomUser.DoesNotExist:
            return None


class TokenVersionJWTAuthentication(JWTAuthentication):
    """JWT authentication that rejects tokens issued before a revocation."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, validated_token = result
        # Enforce the per-login 2FA claim here as well as in TwoFactorVerified:
        # a view that overrides permission_classes must not reopen the account
        # to a token issued before enrolment. The 2FA management endpoints stay
        # reachable so setup, verification, disable and the login challenge can
        # still be completed with a pre-verification token.
        path = getattr(request, 'path_info', '') or ''
        if (
            user.two_factor_enabled
            and validated_token.get('2fa') is not True
            and not path.startswith(TWO_FACTOR_EXEMPT_PREFIXES)
        ):
            # 403 + 2FA_REQUIRED matches TwoFactorVerified's response so
            # clients handle both enforcement layers the same way.
            raise PermissionDenied(TWO_FACTOR_REQUIRED)
        return user, validated_token

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if validated_token.get('token_version', 0) != getattr(user, 'token_version', 0):
            raise AuthenticationFailed('Token has been revoked', code='token_revoked')
        # Logout revokes the exact access token used (jti recorded in the
        # security cache until exp); other sessions of the user are untouched.
        # A cache outage fails closed instead of accepting a maybe-revoked token.
        if is_access_token_revoked(validated_token.get('jti')):
            raise AuthenticationFailed('Token has been revoked', code='token_revoked')
        # Terminating a session revokes every access token that carries its
        # sid, not just the refresh token the session is tracked by.
        if is_session_revoked(validated_token.get('sid')):
            raise AuthenticationFailed('Token has been revoked', code='token_revoked')
        return user
