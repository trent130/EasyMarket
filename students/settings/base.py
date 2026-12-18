import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .env import (
    ALLOW_SQLITE,
    REDIS_HOST,
    _env_flag,
    _env_json_object,
)

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parents[2]

DEBUG = os.getenv('DEBUG', 'False').strip().lower() in {'1', 'true', 'yes', 'on'}


TIME_ZONE = 'UTC'
LANGUAGE_CODE = 'en-us'


CRISPY_TEMPLATE_PACK = 'bootstrap4'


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


AUTH_USER_MODEL = "users.CustomUser"


USE_I18N = True
USE_TZ = True


# Sessions live in the database, not in the cache: a Redis outage must not
# sign every user out or make session lookups fail. The cache stays a
# best-effort layer for everything that can be recomputed.
SESSION_ENGINE = 'django.contrib.sessions.backends.db'


DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
