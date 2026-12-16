"""Production settings must fail closed instead of silently degrading.

Each case imports ``students.settings`` in a fresh subprocess so module-level
validation runs exactly as it would on a real deployment.
"""
import json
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
    'JWT_SIGNING_KEY',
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
    'PAYMENT_HOST',
    'PAYMENT_ATTEMPT_TTL_SECONDS',
    'MPESA_ENVIRONMENT',
    'MPESA_CONSUMER_KEY',
    'MPESA_CONSUMER_SECRET',
    'MPESA_PASSKEY',
    'MPESA_INITIATOR_SECURITY_CREDENTIALS',
    'TWO_FACTOR_ENCRYPTION_KEY',
    'SOCIAL_LINKS',
}

# A production-grade key: >= 50 characters and many unique characters.
_STRONG_SECRET_KEY = (
    'pytest-strong-secret-key-0123456789-abcdefghijklmnopqrstuvwxyz-ABCDEFGHIJ'
)
# JWT signing has its own key and must never reuse SECRET_KEY.
_STRONG_JWT_SIGNING_KEY = (
    'pytest-strong-jwt-signing-key-0123456789-abcdefghijklmnopqrstuvwxyz-ABCDEFGHIJ'
)

_PRODUCTION_ENV = {
    'SECRET_KEY': _STRONG_SECRET_KEY,
    'JWT_SIGNING_KEY': _STRONG_JWT_SIGNING_KEY,
    'DEBUG': 'False',
    'ALLOWED_HOSTS': 'example.com',
    'FRONTEND_URL': 'https://frontend.example.com',
    'CORS_ALLOWED_ORIGINS': 'https://frontend.example.com',
    'DB_NAME': 'easymarket',
    'REDIS_HOST': 'redis',
    'PAYMENT_HOST': 'https://easymarket.example.com',
    'MPESA_ENVIRONMENT': 'sandbox',
    'MPESA_CONSUMER_KEY': 'test-consumer-key',
    'MPESA_CONSUMER_SECRET': 'test-consumer-secret',
    'MPESA_PASSKEY': 'test-passkey',
    'MPESA_INITIATOR_SECURITY_CREDENTIALS': 'test-initiator-security-credential',
}

# Development-mode baseline: only the production strength rules are relaxed,
# the JWT signing key is validated in DEBUG too.
_DEBUG_ENV = {
    'SECRET_KEY': 'test',
    'JWT_SIGNING_KEY': _STRONG_JWT_SIGNING_KEY,
    'DEBUG': 'True',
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
    _assert_boots(tmp_path, _DEBUG_ENV)


@pytest.mark.parametrize(
    'secret_key',
    [
        'change_me',
        'django-insecure-change-me-in-production',
        'your-secret-key-here-generate-with-python-secrets',
    ],
)
def test_debug_rejects_known_default_secret_keys(tmp_path, secret_key):
    # DEBUG only relaxes the strength rules: a publicly known key is refused
    # in every mode, so it can never sign sessions or tokens.
    overrides = {**_DEBUG_ENV, 'SECRET_KEY': secret_key}
    _assert_fails(tmp_path, overrides, 'SECRET_KEY must not be a known default value')


@pytest.mark.parametrize(
    'jwt_signing_key, message',
    [
        ('short-key', 'JWT_SIGNING_KEY must be at least 50 characters'),
        ('a' * 50, 'JWT_SIGNING_KEY must contain at least 5 unique characters'),
        ('change_me', 'JWT_SIGNING_KEY must not be a known default value'),
        (_STRONG_SECRET_KEY, 'JWT_SIGNING_KEY must differ from SECRET_KEY'),
    ],
)
def test_rejects_weak_jwt_signing_keys(tmp_path, jwt_signing_key, message):
    overrides = {**_PRODUCTION_ENV, 'JWT_SIGNING_KEY': jwt_signing_key}
    _assert_fails(tmp_path, overrides, message)


def test_jwt_signing_key_is_required_even_in_debug(tmp_path):
    overrides = dict(_DEBUG_ENV)
    del overrides['JWT_SIGNING_KEY']
    _assert_fails(tmp_path, overrides, 'JWT_SIGNING_KEY must be set')


def test_jwt_signing_key_is_validated_even_in_debug(tmp_path):
    overrides = {**_DEBUG_ENV, 'JWT_SIGNING_KEY': 'change_me'}
    _assert_fails(
        tmp_path, overrides, 'JWT_SIGNING_KEY must not be a known default value'
    )


def test_simple_jwt_signing_key_is_dedicated(tmp_path):
    code = (
        'import students.settings as s\n'
        f'assert s.SIMPLE_JWT["SIGNING_KEY"] == {_STRONG_JWT_SIGNING_KEY!r}\n'
        'assert s.SIMPLE_JWT["SIGNING_KEY"] != s.SECRET_KEY\n'
    )
    result = _run_settings_code(tmp_path, _PRODUCTION_ENV, code)
    assert result.returncode == 0, result.stderr


def test_production_boots_with_full_env(tmp_path):
    _assert_boots(tmp_path, _PRODUCTION_ENV)


@pytest.mark.parametrize(
    'secret_key, message',
    [
        ('short-secret', 'SECRET_KEY must be at least 50 characters'),
        ('a' * 50, 'SECRET_KEY must contain at least 5 unique characters'),
        ('change_me', 'SECRET_KEY must not be a known default value'),
        (
            'django-insecure-change-me-in-production',
            'SECRET_KEY must not be a known default value',
        ),
    ],
)
def test_production_rejects_weak_secret_keys(tmp_path, secret_key, message):
    overrides = {**_PRODUCTION_ENV, 'SECRET_KEY': secret_key}
    _assert_fails(tmp_path, overrides, message)


@pytest.mark.parametrize(
    'missing, message',
    [
        ('ALLOWED_HOSTS', 'ALLOWED_HOSTS must be set'),
        ('SECRET_KEY', 'SECRET_KEY must be set'),
        ('JWT_SIGNING_KEY', 'JWT_SIGNING_KEY must be set'),
        ('FRONTEND_URL', 'FRONTEND_URL must be set'),
        ('CORS_ALLOWED_ORIGINS', 'CORS_ALLOWED_ORIGINS must be set'),
        ('DB_NAME', 'DB_NAME must be set'),
        ('REDIS_HOST', 'REDIS_HOST must be set'),
        ('PAYMENT_HOST', 'PAYMENT_HOST must be set'),
        ('MPESA_CONSUMER_KEY', 'M-Pesa is not configured'),
        ('MPESA_CONSUMER_SECRET', 'M-Pesa is not configured'),
        ('MPESA_PASSKEY', 'M-Pesa is not configured'),
        ('MPESA_INITIATOR_SECURITY_CREDENTIALS', 'M-Pesa is not configured'),
        ('MPESA_ENVIRONMENT', "MPESA_ENVIRONMENT must be explicitly 'sandbox' or 'production'"),
    ],
)
def test_production_requires_env(tmp_path, missing, message):
    overrides = dict(_PRODUCTION_ENV)
    del overrides[missing]
    _assert_fails(tmp_path, overrides, message)


def test_production_requires_https_payment_host(tmp_path):
    overrides = {**_PRODUCTION_ENV, 'PAYMENT_HOST': 'http://easymarket.example.com'}
    _assert_fails(tmp_path, overrides, 'PAYMENT_HOST must use HTTPS')


@pytest.mark.parametrize('value', ['', '   '])
def test_production_rejects_empty_mpesa_initiator_credentials(tmp_path, value):
    # Present but blank is the same failure as missing: never boot production
    # with an empty credential.
    overrides = {**_PRODUCTION_ENV, 'MPESA_INITIATOR_SECURITY_CREDENTIALS': value}
    _assert_fails(
        tmp_path,
        overrides,
        'MPESA_INITIATOR_SECURITY_CREDENTIALS must be set when DEBUG=False',
    )


@pytest.mark.parametrize('environment', ['', 'staging', 'prod'])
def test_mpesa_environment_must_be_explicit(tmp_path, environment):
    overrides = {**_PRODUCTION_ENV, 'MPESA_ENVIRONMENT': environment}
    _assert_fails(
        tmp_path,
        overrides,
        "MPESA_ENVIRONMENT must be explicitly 'sandbox' or 'production'",
    )


def test_empty_mpesa_environment_fails_even_in_debug(tmp_path):
    # Empty used to mean production endpoints; it is now rejected.
    _assert_fails(
        tmp_path,
        {**_DEBUG_ENV, 'MPESA_ENVIRONMENT': ''},
        "MPESA_ENVIRONMENT must be explicitly 'sandbox' or 'production'",
    )


@pytest.mark.parametrize(
    'name, value, message',
    [
        ('PAYMENT_ATTEMPT_TTL_SECONDS', '0', 'PAYMENT_ATTEMPT_TTL_SECONDS must be >= 1'),
        ('PAYMENT_ATTEMPT_TTL_SECONDS', 'soon', 'PAYMENT_ATTEMPT_TTL_SECONDS must be an integer'),
        ('REDIS_PORT', '70000', 'REDIS_PORT must be <= 65535'),
        ('REDIS_PORT', '0', 'REDIS_PORT must be >= 1'),
        ('REDIS_DB', '-1', 'REDIS_DB must be >= 0'),
        ('TRUSTED_PROXY_COUNT', '-1', 'TRUSTED_PROXY_COUNT must be >= 0'),
    ],
)
def test_numeric_env_values_are_validated(tmp_path, name, value, message):
    overrides = {**_PRODUCTION_ENV, name: value}
    _assert_fails(tmp_path, overrides, message)


def _social_links(tmp_path, overrides):
    code = (
        'import json\n'
        'import students.settings as s\n'
        'print(json.dumps(s.SOCIAL_LINKS))\n'
    )
    result = _run_settings_code(tmp_path, overrides, code)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_social_links_default_to_empty(tmp_path):
    assert _social_links(tmp_path, _DEBUG_ENV) == {}


def test_social_links_can_come_from_env(tmp_path):
    links = {'github': 'https://github.com/acme'}
    overrides = {**_DEBUG_ENV, 'SOCIAL_LINKS': json.dumps(links)}
    assert _social_links(tmp_path, overrides) == links


@pytest.mark.parametrize('value', ['not-json', '["https://example.com"]'])
def test_social_links_must_be_a_json_object(tmp_path, value):
    overrides = {**_DEBUG_ENV, 'SOCIAL_LINKS': value}
    _assert_fails(tmp_path, overrides, 'SOCIAL_LINKS must be')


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


def _parse_env_file(path):
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        values[key.strip()] = value.strip()
    return values


def test_dev_env_example_stays_bootable(tmp_path):
    # README step: copy .env.example and replace the SECRET_KEY and
    # JWT_SIGNING_KEY placeholders.
    values = _parse_env_file(BASE_DIR / '.env.example')
    values['SECRET_KEY'] = 'dev-secret'
    values['JWT_SIGNING_KEY'] = _STRONG_JWT_SIGNING_KEY
    assert values['DEBUG'] == 'True'
    _assert_boots(tmp_path, values)


def test_production_env_example_is_complete(tmp_path):
    # Fill the secrets an operator must provide; everything else must already
    # be present in the template for a production boot to succeed.
    values = _parse_env_file(BASE_DIR / '.env.production.example')
    values.update({
        'SECRET_KEY': _STRONG_SECRET_KEY,
        'JWT_SIGNING_KEY': _STRONG_JWT_SIGNING_KEY,
        'MPESA_CONSUMER_KEY': 'prod-consumer-key',
        'MPESA_CONSUMER_SECRET': 'prod-consumer-secret',
        'MPESA_PASSKEY': 'prod-passkey',
        'MPESA_INITIATOR_SECURITY_CREDENTIALS': 'prod-initiator-security-credential',
    })
    assert values['DEBUG'] == 'False'
    _assert_boots(tmp_path, values)
