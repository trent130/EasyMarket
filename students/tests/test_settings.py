"""Production settings must fail closed instead of silently degrading.

Each case imports ``students.settings`` in a fresh subprocess so module-level
validation runs exactly as it would on a real deployment.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Environment variables students/settings.py reads that must not leak in from
# the developer's shell or CI environment.
_SETTINGS_ENV = {
    'SECRET_KEY',
    'DEBUG',
    'ALLOWED_HOSTS',
    'FRONTEND_URL',
    'CORS_ALLOWED_ORIGINS',
    'CSRF_TRUSTED_ORIGINS',
    'DB_NAME',
    'REDIS_HOST',
    'REDIS_PORT',
    'REDIS_DB',
    'ALLOW_SQLITE',
    'ALLOW_IN_MEMORY_CHANNEL_LAYER',
    'TRUSTED_PROXY_COUNT',
}

_PRODUCTION_ENV = {
    'SECRET_KEY': 'test-secret-key-not-for-deployment',
    'DEBUG': 'False',
    'ALLOWED_HOSTS': 'example.com',
    'FRONTEND_URL': 'https://frontend.example.com',
    'CORS_ALLOWED_ORIGINS': 'https://frontend.example.com',
    'DB_NAME': 'easymarket',
    'REDIS_HOST': 'redis',
}


def _run_settings_code(tmp_path, overrides, code):
    env = {key: value for key, value in os.environ.items() if key not in _SETTINGS_ENV}
    env.update(overrides)
    env['PYTHONPATH'] = str(BASE_DIR)
    # Run outside the repo so load_dotenv() cannot pick up a developer .env.
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _run_settings(tmp_path, overrides):
    return _run_settings_code(tmp_path, overrides, 'import students.settings')


def _assert_boots(tmp_path, overrides):
    result = _run_settings(tmp_path, overrides)
    assert result.returncode == 0, result.stderr


def _assert_fails(tmp_path, overrides, message):
    result = _run_settings(tmp_path, overrides)
    assert result.returncode != 0, 'settings imported but should have failed'
    assert 'ImproperlyConfigured' in result.stderr
    assert message in result.stderr


def test_debug_boots_with_minimal_env(tmp_path):
    _assert_boots(tmp_path, {'SECRET_KEY': 'test', 'DEBUG': 'True'})


def test_production_boots_with_full_env(tmp_path):
    _assert_boots(tmp_path, _PRODUCTION_ENV)


@pytest.mark.parametrize(
    'missing, message',
    [
        ('ALLOWED_HOSTS', 'ALLOWED_HOSTS must be set'),
        ('FRONTEND_URL', 'FRONTEND_URL must be set'),
        ('CORS_ALLOWED_ORIGINS', 'CORS_ALLOWED_ORIGINS must be set'),
        ('DB_NAME', 'DB_NAME must be set'),
        ('REDIS_HOST', 'REDIS_HOST must be set'),
    ],
)
def test_production_requires_env(tmp_path, missing, message):
    overrides = dict(_PRODUCTION_ENV)
    del overrides[missing]
    _assert_fails(tmp_path, overrides, message)


def test_sqlite_requires_explicit_opt_in(tmp_path):
    overrides = {**_PRODUCTION_ENV, 'ALLOW_SQLITE': '1'}
    del overrides['DB_NAME']
    _assert_boots(tmp_path, overrides)


def test_in_memory_channel_layer_requires_explicit_opt_in(tmp_path):
    overrides = {**_PRODUCTION_ENV, 'ALLOW_IN_MEMORY_CHANNEL_LAYER': '1'}
    del overrides['REDIS_HOST']
    _assert_boots(tmp_path, overrides)


def test_redis_is_best_effort_but_auth_cache_fails_closed(tmp_path):
    code = (
        'import students.settings as s\n'
        'assert s.CACHES["default"]["OPTIONS"]["IGNORE_EXCEPTIONS"] is True\n'
        'assert "IGNORE_EXCEPTIONS" not in s.CACHES["security"]["OPTIONS"]\n'
        'assert s.SESSION_ENGINE == "django.contrib.sessions.backends.db"\n'
    )
    result = _run_settings_code(tmp_path, _PRODUCTION_ENV, code)
    assert result.returncode == 0, result.stderr
