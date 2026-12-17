"""Scoped DRF throttles for authentication endpoints."""
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle


class AuthEndpointRateThrottle(SimpleRateThrottle):
    """IP-keyed throttle for the public authentication endpoints.

    SimpleRateThrottle (not AnonRateThrottle) so an authenticated caller
    cannot bypass the limit: these endpoints are public either way.
    """

    def get_cache_key(self, request, view):
        return self.cache_format % {
            'scope': self.scope,
            'ident': self.get_ident(request),
        }


class SignInThrottle(AuthEndpointRateThrottle):
    scope = 'auth_signin'


class SignUpThrottle(AuthEndpointRateThrottle):
    scope = 'auth_signup'


class TokenObtainThrottle(AuthEndpointRateThrottle):
    scope = 'auth_token'


class TokenRefreshThrottle(AuthEndpointRateThrottle):
    scope = 'auth_token_refresh'


class TwoFactorChallengeThrottle(AuthEndpointRateThrottle):
    scope = 'auth_2fa_challenge'


class TwoFactorManageThrottle(UserRateThrottle):
    scope = 'auth_2fa_manage'


class PasswordResetThrottle(AuthEndpointRateThrottle):
    scope = 'auth_password_reset'
