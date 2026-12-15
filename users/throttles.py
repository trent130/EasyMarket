"""Scoped DRF throttles for authentication endpoints."""
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle


class SignInThrottle(AnonRateThrottle):
    scope = 'auth_signin'


class SignUpThrottle(AnonRateThrottle):
    scope = 'auth_signup'


class TokenObtainThrottle(AnonRateThrottle):
    scope = 'auth_token'


class TokenRefreshThrottle(AnonRateThrottle):
    scope = 'auth_token_refresh'


class TwoFactorChallengeThrottle(AnonRateThrottle):
    scope = 'auth_2fa_challenge'


class TwoFactorManageThrottle(UserRateThrottle):
    scope = 'auth_2fa_manage'


class PasswordResetThrottle(AnonRateThrottle):
    scope = 'auth_password_reset'
