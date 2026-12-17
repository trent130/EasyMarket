import json
import os
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

PAYMENT_MODEL = 'students.Payment'
PAYMENT_VARIANTS = {
    'default': ('payments.dummy.DummyProvider', {
        'url': '/payment/process/',
    }),
}

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.getenv('DEBUG', 'False').strip().lower() in {'1', 'true', 'yes', 'on'}


def _env_int(name, default, minimum=None, maximum=None):
    """Read an integer env var and enforce its range at boot."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            raise ImproperlyConfigured(
                f'{name} must be an integer, got {raw!r}'
            ) from None
    if minimum is not None and value < minimum:
        raise ImproperlyConfigured(f'{name} must be >= {minimum}, got {value}')
    if maximum is not None and value > maximum:
        raise ImproperlyConfigured(f'{name} must be <= {maximum}, got {value}')
    return value


def _env_json_object(name, default):
    """Read a JSON object env var, failing closed on malformed values."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise ImproperlyConfigured(f'{name} must be valid JSON') from None
    if not isinstance(value, dict):
        raise ImproperlyConfigured(f'{name} must be a JSON object')
    return value


# Public origin the app is reachable at. Payment providers call back to it,
# so in production it must be set and must be HTTPS.
PAYMENT_HOST = os.getenv(
    'PAYMENT_HOST', 'http://localhost:8000' if DEBUG else ''
).strip()
if not DEBUG:
    if not PAYMENT_HOST:
        raise ImproperlyConfigured('PAYMENT_HOST must be set when DEBUG=False')
    if not PAYMENT_HOST.startswith('https://'):
        raise ImproperlyConfigured('PAYMENT_HOST must use HTTPS when DEBUG=False')

# Log to stdout only: containers ship logs off the machine, and nothing should
# write log files into the source tree. Production runs at INFO.
_LOG_LEVEL = 'DEBUG' if DEBUG else 'INFO'
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'console': {
            'format': '{asctime} {levelname} {name} {module}:{lineno} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'stream': 'ext://sys.stdout',
            'formatter': 'console',
            'level': _LOG_LEVEL,
        },
    },
    'root': {
        'handlers': ['console'],
        'level': _LOG_LEVEL,
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': _LOG_LEVEL,
            'propagate': False,
        },
        'users': {
            'handlers': ['console'],
            'level': _LOG_LEVEL,
            'propagate': False,
        },
    },
}

MPESA_CALLBACK_URL = os.getenv('MPESA_CALLBACK_URL', 'mpesa_callback')
# Empty used to fall through to production endpoints in payment/config.py.
# Require sandbox|production explicitly: unset defaults to sandbox in dev,
# and production must state which environment it talks to.
MPESA_ENVIRONMENT = os.getenv(
    'MPESA_ENVIRONMENT', 'sandbox' if DEBUG else ''
).strip().lower()
if MPESA_ENVIRONMENT not in {'sandbox', 'production'}:
    raise ImproperlyConfigured(
        "MPESA_ENVIRONMENT must be explicitly 'sandbox' or 'production'"
    )
MPESA_CONSUMER_KEY = os.getenv('MPESA_CONSUMER_KEY')
MPESA_CONSUMER_SECRET = os.getenv('MPESA_CONSUMER_SECRET')
MPESA_SHORTCODE = os.getenv('MPESA_SHORTCODE', '174379')
MPESA_EXPRESS_SHORTCODE = os.getenv('MPESA_EXPRESS_SHORTCODE', '174379')
MPESA_SHORTCODE_TYPE = os.getenv('MPESA_SHORTCODE_TYPE', 'paybill')
MPESA_PASSKEY = os.getenv('MPESA_PASSKEY')
MPESA_INITIATOR_USERNAME = os.getenv('MPESA_INITIATOR_USERNAME')
MPESA_INITIATOR_SECURITY_CREDENTIALS = os.getenv('MPESA_INITIATOR_SECURITY_CREDENTIALS')
if not DEBUG:
    # Credential material only: shortcodes, the initiator username and the
    # callback allowlist have safe defaults / are not secrets.
    _missing_mpesa = [
        name
        for name in (
            'MPESA_CONSUMER_KEY',
            'MPESA_CONSUMER_SECRET',
            'MPESA_PASSKEY',
            'MPESA_INITIATOR_SECURITY_CREDENTIALS',
        )
        if not os.getenv(name, '').strip()
    ]
    if _missing_mpesa:
        raise ImproperlyConfigured(
            'M-Pesa is not configured: '
            + ', '.join(_missing_mpesa)
            + ' must be set when DEBUG=False'
        )
# Optional comma-separated allowlist of source IPs for M-Pesa callbacks.
# When empty the allowlist check is disabled (e.g. local development).
MPESA_CALLBACK_IP_ALLOWLIST = [
    ip.strip()
    for ip in os.getenv('MPESA_CALLBACK_IP_ALLOWLIST', '').split(',')
    if ip.strip()
]

# A pending payment attempt older than this is stale: `expire_stale_payments`
# resolves it with the provider and cancels unpaid orders, releasing stock.
PAYMENT_ATTEMPT_TTL_SECONDS = _env_int(
    'PAYMENT_ATTEMPT_TTL_SECONDS', 24 * 60 * 60, minimum=1
)

TIME_ZONE = 'UTC'
LANGUAGE_CODE = 'en-us'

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


def _env_list(name, default=''):
    return [item.strip() for item in os.getenv(name, default).split(',') if item.strip()]


def _env_flag(name):
    return os.getenv(name, '').strip().lower() in {'1', 'true', 'yes', 'on'}


# Key material for encrypting 2FA secrets at rest (users.utils.crypto).
# Comma-separated list: the first key encrypts new values, every key is tried
# when decrypting, so a key can be rotated by prepending the new one. When
# unset, a SECRET_KEY-derived key is used (existing data keeps decrypting
# either way). See docs/operations.md for the rotation procedure.
TWO_FACTOR_ENCRYPTION_KEYS = _env_list('TWO_FACTOR_ENCRYPTION_KEY')


# Explicit escape hatches for production. Without them, DEBUG=False refuses to
# fall back silently to SQLite or in-memory channel layers/cache.
ALLOW_SQLITE = _env_flag('ALLOW_SQLITE')
ALLOW_IN_MEMORY_CHANNEL_LAYER = _env_flag('ALLOW_IN_MEMORY_CHANNEL_LAYER')

ALLOWED_HOSTS = _env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1' if DEBUG else '')
if not DEBUG and not ALLOWED_HOSTS:
    raise ImproperlyConfigured('ALLOWED_HOSTS must be set when DEBUG=False')

# One backend only: a second one could authenticate a different account than
# the one the lockout resolved (EmailOrUsernameModelBackend already subclasses
# ModelBackend, so permissions and get_user keep working).
AUTHENTICATION_BACKENDS = [
    'users.authentication.EmailOrUsernameModelBackend',
]

CRISPY_TEMPLATE_PACK = 'bootstrap4'

REDIS_HOST = os.getenv('REDIS_HOST', '').strip()
REDIS_PORT = _env_int('REDIS_PORT', 6379, minimum=1, maximum=65535)
REDIS_DB = _env_int('REDIS_DB', 0, minimum=0)
# Number of reverse proxies in front of the app. 0 means X-Forwarded-For is
# untrusted and the client IP comes from REMOTE_ADDR.
TRUSTED_PROXY_COUNT = _env_int('TRUSTED_PROXY_COUNT', 0, minimum=0)

if not REDIS_HOST and not DEBUG and not ALLOW_IN_MEMORY_CHANNEL_LAYER:
    raise ImproperlyConfigured(
        'REDIS_HOST must be set when DEBUG=False '
        '(or set ALLOW_IN_MEMORY_CHANNEL_LAYER=1 to accept in-memory '
        'channel layer/cache)'
    )

# Only trust X-Forwarded-Proto when a proxy is explicitly configured.
if TRUSTED_PROXY_COUNT > 0:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'marketplace.apps.MarketplaceConfig',
    'chat.apps.ChatConfig',
    'products.apps.ProductsConfig',
    'orders.apps.OrdersConfig',
    'payment.apps.PaymentConfig',
    'adminapp.apps.AdminappConfig',
    'staticpages.apps.StaticpagesConfig',
    'users.apps.UsersConfig',
    'events.apps.EventsConfig',

    'django_daraja',
    'widget_tweaks',
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'channels',
    'crispy_forms',
]

if DEBUG:
    # Live-reload is a development convenience only.
    INSTALLED_APPS.append('livereload')

if REDIS_HOST:
    INSTALLED_APPS.append('django_redis')

if REDIS_HOST:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {
                "hosts": [(REDIS_HOST, REDIS_PORT)],
            },
        },
    }
    CACHES = {
        # Best-effort caches (throttles, listings, M-Pesa tokens): a Redis
        # outage degrades them, it must not take the site down.
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': f'redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}',
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'IGNORE_EXCEPTIONS': True,
            }
        },
        # Auth-critical state (lockout counters, 2FA challenges, TOTP replay
        # guard): errors propagate so the code can fail closed with a 503.
        # Do not add IGNORE_EXCEPTIONS here - a silent miss would be read as
        # "no failures recorded" and disable the lockout.
        'security': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': f'redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}',
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
            }
        },
    }
else:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        },
    }
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        },
        'security': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'security',
        },
    }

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

ASGI_APPLICATION = 'students.asgi.application'

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'users.middlewares.two_factor_session.TwoFactorSessionMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    MIDDLEWARE.append('livereload.middleware.LiveReloadScript')

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Under daphne (used in development via watcher.py) nothing else serves
# static files, so in DEBUG let WhiteNoise use the staticfiles finders.
WHITENOISE_USE_FINDERS = DEBUG

# Media locations are deployment configuration: MEDIA_ROOT points at a
# mounted volume (or any persistent path) so uploads survive redeploys.
MEDIA_URL = os.getenv('MEDIA_URL') or '/media/'
MEDIA_ROOT = Path(os.getenv('MEDIA_ROOT') or BASE_DIR / 'media')

# Media layout:
# - MEDIA_ROOT holds public uploads (product images, avatars, ...).
# - MEDIA_PRIVATE_PREFIX is a sub-directory of MEDIA_ROOT that holds
#   sensitive uploads (e.g. verification documents). It must NEVER be
#   served directly: students/urls.py excludes it even in DEBUG, and the
#   production web server / object storage must only expose MEDIA_URL
#   without this prefix. Sensitive files are downloaded through
#   authenticated views instead (e.g. adminapp verification download).
# - In production Django does not serve media at all; a fronting web
#   server (or object storage) serves the public part of MEDIA_ROOT.
#   WhiteNoise only serves STATIC_ROOT.
# - Ops: `manage.py migrate` runs adminapp migration 0003, which moves
#   legacy verification documents from the public
#   verification_documents/ directory into the private prefix and
#   updates their rows. It is idempotent and safe to re-run on deploy.
MEDIA_PRIVATE_PREFIX = 'private'

# Django 6 removed the STATICFILES_STORAGE setting in favour of STORAGES.
# Production serves compressed, manifest-hashed static files through
# WhiteNoise; DEBUG keeps plain storage so local development does not need a
# collectstatic run.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': (
            'django.contrib.staticfiles.storage.StaticFilesStorage'
            if DEBUG
            else 'whitenoise.storage.CompressedManifestStaticFilesStorage'
        ),
    },
}

ROOT_URLCONF = 'students.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'students.wsgi.application'

# Use PostgreSQL when DB_NAME is set, otherwise fall back to SQLite for local
# dev. Production refuses the SQLite fallback unless explicitly opted in.
_DB_NAME = os.getenv('DB_NAME', '').strip()
if not _DB_NAME and not DEBUG and not ALLOW_SQLITE:
    raise ImproperlyConfigured(
        'DB_NAME must be set when DEBUG=False '
        '(or set ALLOW_SQLITE=1 to accept SQLite)'
    )
if _DB_NAME:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': _DB_NAME,
            'USER': os.getenv('DB_USER', 'easymarket_user'),
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD')

if EMAIL_HOST_USER and EMAIL_HOST_PASSWORD:
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    EMAIL_HOST = 'smtp.gmail.com'
    EMAIL_PORT = 587
    EMAIL_USE_TLS = True
else:
    EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'

DEFAULT_FROM_EMAIL = os.getenv(
    'DEFAULT_FROM_EMAIL', EMAIL_HOST_USER or 'no-reply@easymarket.local'
)

# Public site settings exposed by GET /api/settings/ and used for contact
# notifications. They are plain settings (not the adminapp.SystemSettings row)
# so a missing database row can never break the public endpoint.
SITE_NAME = os.getenv('SITE_NAME', 'EasyMarket')
SITE_DESCRIPTION = os.getenv(
    'SITE_DESCRIPTION', 'Student marketplace for buying and selling'
)
CONTACT_EMAIL = os.getenv('CONTACT_EMAIL') or DEFAULT_FROM_EMAIL
CONTACT_PHONE = os.getenv('CONTACT_PHONE', '')
SOCIAL_LINKS = _env_json_object('SOCIAL_LINKS', {})
MAINTENANCE_MODE = _env_flag('MAINTENANCE_MODE')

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

AUTH_USER_MODEL = "users.CustomUser"

USE_I18N = True
USE_TZ = True

# Sessions live in the database, not in the cache: a Redis outage must not
# sign every user out or make session lookups fail. The cache stays a
# best-effort layer for everything that can be recomputed.
SESSION_ENGINE = 'django.contrib.sessions.backends.db'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
