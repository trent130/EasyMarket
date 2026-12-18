import json
import os

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()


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


def _env_list(name, default=''):
    return [item.strip() for item in os.getenv(name, default).split(',') if item.strip()]


def _env_flag(name):
    return os.getenv(name, '').strip().lower() in {'1', 'true', 'yes', 'on'}


# Explicit escape hatches for production. Without them, DEBUG=False refuses to
# fall back silently to SQLite or in-memory channel layers/cache.
ALLOW_SQLITE = _env_flag('ALLOW_SQLITE')
ALLOW_IN_MEMORY_CHANNEL_LAYER = _env_flag('ALLOW_IN_MEMORY_CHANNEL_LAYER')


REDIS_HOST = os.getenv('REDIS_HOST', '').strip()
REDIS_PORT = _env_int('REDIS_PORT', 6379, minimum=1, maximum=65535)
REDIS_DB = _env_int('REDIS_DB', 0, minimum=0)
# Number of reverse proxies in front of the app. 0 means X-Forwarded-For is
# untrusted and the client IP comes from REMOTE_ADDR.
TRUSTED_PROXY_COUNT = _env_int('TRUSTED_PROXY_COUNT', 0, minimum=0)
