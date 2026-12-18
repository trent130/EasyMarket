
from django.core.exceptions import ImproperlyConfigured

from .base import DEBUG
from .env import (
    ALLOW_IN_MEMORY_CHANNEL_LAYER,
    REDIS_DB,
    REDIS_HOST,
    REDIS_PORT,
)

if not REDIS_HOST and not DEBUG and not ALLOW_IN_MEMORY_CHANNEL_LAYER:
    raise ImproperlyConfigured(
        'REDIS_HOST must be set when DEBUG=False '
        '(or set ALLOW_IN_MEMORY_CHANNEL_LAYER=1 to accept in-memory '
        'channel layer/cache)'
    )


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
