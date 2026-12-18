import os
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured

from .base import DEBUG
from .env import (
    TRUSTED_PROXY_COUNT,
    _env_list,
)

# Publicly known values that must never sign tokens for a real deployment.
# They are rejected regardless of DEBUG: a stable local secret belongs in the
# untracked .env file, not in the source tree.
_LEGACY_SECRET_KEY_PLACEHOLDERS = {
    'django-insecure-change-me-in-production',
    'your-secret-key-here-generate-with-python-secrets',
}
_KNOWN_DEFAULT_SECRET_KEYS = _LEGACY_SECRET_KEY_PLACEHOLDERS | {'change_me'}

_secret_key = os.getenv('SECRET_KEY', '').strip()
if not _secret_key:
    raise ImproperlyConfigured('SECRET_KEY must be set')
if _secret_key in _KNOWN_DEFAULT_SECRET_KEYS:
    raise ImproperlyConfigured('SECRET_KEY must not be a known default value')
if not DEBUG:
    if len(_secret_key) < 50:
        raise ImproperlyConfigured(
            'SECRET_KEY must be at least 50 characters when DEBUG=False '
            f'(got {len(_secret_key)})'
        )
    if len(set(_secret_key)) < 5:
        raise ImproperlyConfigured(
            'SECRET_KEY must contain at least 5 unique characters when DEBUG=False'
        )
SECRET_KEY = _secret_key


# Key material for encrypting 2FA secrets at rest (users.utils.crypto).
# Comma-separated list: the first key encrypts new values, every key is tried
# when decrypting, so a key can be rotated by prepending the new one. When
# unset, a SECRET_KEY-derived key is used (existing data keeps decrypting
# either way). See docs/operations.md for the rotation procedure.
TWO_FACTOR_ENCRYPTION_KEYS = _env_list('TWO_FACTOR_ENCRYPTION_KEY')


ALLOWED_HOSTS = _env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1' if DEBUG else '')
if not DEBUG and not ALLOWED_HOSTS:
    raise ImproperlyConfigured('ALLOWED_HOSTS must be set when DEBUG=False')

# One backend only: a second one could authenticate a different account than
# the one the lockout resolved (EmailOrUsernameModelBackend already subclasses
# ModelBackend, so permissions and get_user keep working).
AUTHENTICATION_BACKENDS = [
    'users.authentication.EmailOrUsernameModelBackend',
]


# Only trust X-Forwarded-Proto when a proxy is explicitly configured.
if TRUSTED_PROXY_COUNT > 0:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')


# CORS settings
# FRONTEND_URL is the public origin of the frontend; CORS_ALLOWED_ORIGINS is
# the explicit allowlist. Neither has a localhost default in production.
FRONTEND_URL = os.getenv(
    'FRONTEND_URL', 'http://localhost:3000' if DEBUG else ''
).strip()
CORS_ALLOWED_ORIGINS = _env_list(
    'CORS_ALLOWED_ORIGINS',
    'http://localhost:3000,http://127.0.0.1:3000' if DEBUG else '',
)

if not DEBUG:
    if not FRONTEND_URL:
        raise ImproperlyConfigured('FRONTEND_URL must be set when DEBUG=False')
    if not CORS_ALLOWED_ORIGINS:
        raise ImproperlyConfigured('CORS_ALLOWED_ORIGINS must be set when DEBUG=False')

# Django's CSRF checks need the frontend origins too (they are cross-origin to
# the API). Derive them from FRONTEND_URL unless set explicitly.
CSRF_TRUSTED_ORIGINS = _env_list('CSRF_TRUSTED_ORIGINS', FRONTEND_URL)

CORS_ALLOW_CREDENTIALS = True

CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    'x-refresh-token',
]


# REST Framework settings
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'users.authentication.TokenVersionJWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
        'users.permissions.TwoFactorVerified',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 10,
    # Auth cache outages are reported as 503 instead of 500 (fail closed).
    'EXCEPTION_HANDLER': 'users.exceptions.api_exception_handler',
    # Same trust decision as users.utils.lockout.client_ip: never read
    # X-Forwarded-For unless proxies are explicitly configured.
    'NUM_PROXIES': TRUSTED_PROXY_COUNT,
    'DEFAULT_THROTTLE_RATES': {
        'auth_signin': '10/min',
        'auth_signup': '10/min',
        'auth_token': '10/min',
        'auth_token_refresh': '30/min',
        'auth_2fa_challenge': '10/min',
        'auth_2fa_manage': '10/min',
        'auth_password_reset': '5/min',
        # Public write endpoints, IP-keyed (see staticpages/views.py and
        # payment/views.py). Bounded to stop form spam and audit-log flooding.
        'public_contact': '5/min',
        'public_newsletter': '5/min',
        'mpesa_status_result': '120/min',
        # M-Pesa callback webhooks are unauthenticated as well: the same
        # per-IP ceiling keeps a forged callback from flooding the audit
        # trail or driving outbound provider queries without limit.
        'mpesa_callback': '120/min',
        'mpesa_validation': '120/min',
        'mpesa_reversal_callback': '120/min',
    }
}


# JWT signing uses a dedicated key, never SECRET_KEY: a leaked dev default or
# a session-key rotation must not be able to mint access tokens. Validated on
# every boot, DEBUG included, so it can never silently fall back.
_KNOWN_DEFAULT_JWT_SIGNING_KEYS = _KNOWN_DEFAULT_SECRET_KEYS | {
    'your-jwt-signing-key-here-generate-with-python-secrets',
}
_jwt_signing_key = os.getenv('JWT_SIGNING_KEY', '').strip()
if not _jwt_signing_key:
    raise ImproperlyConfigured('JWT_SIGNING_KEY must be set')
if _jwt_signing_key in _KNOWN_DEFAULT_JWT_SIGNING_KEYS:
    raise ImproperlyConfigured('JWT_SIGNING_KEY must not be a known default value')
if _jwt_signing_key == _secret_key:
    raise ImproperlyConfigured('JWT_SIGNING_KEY must differ from SECRET_KEY')
if len(_jwt_signing_key) < 50:
    raise ImproperlyConfigured(
        'JWT_SIGNING_KEY must be at least 50 characters '
        f'(got {len(_jwt_signing_key)})'
    )
if len(set(_jwt_signing_key)) < 5:
    raise ImproperlyConfigured(
        'JWT_SIGNING_KEY must contain at least 5 unique characters'
    )

# JWT Settings
SIMPLE_JWT = {
    'SIGNING_KEY': _jwt_signing_key,
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=1),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
}


if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SAMESITE = 'Strict'

# The container healthcheck talks plain HTTP on the internal network, so
# /healthz must not be redirected to HTTPS.
SECURE_REDIRECT_EXEMPT = [r'^healthz/?$']


AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]
