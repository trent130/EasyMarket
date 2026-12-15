"""Production settings must fail closed instead of silently degrading.

Each case imports ``students.settings`` in a fresh subprocess so module-level
validation runs exactly as it would on a real deployment.
"""
import json
import os
import re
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
    'PAYMENT_HOST',
    'PAYMENT_ATTEMPT_TTL_SECONDS',
    'MPESA_ENVIRONMENT',
    'MPESA_CONSUMER_KEY',
    'MPESA_CONSUMER_SECRET',
    'MPESA_PASSKEY',
    'TWO_FACTOR_ENCRYPTION_KEY',
    'SOCIAL_LINKS',
    'EMAIL_HOST_USER',
    'EMAIL_HOST_PASSWORD',
}

# A production-grade key: >= 50 characters and many unique characters.
_STRONG_SECRET_KEY = (
    'pytest-strong-secret-key-0123456789-abcdefghijklmnopqrstuvwxyz-ABCDEFGHIJ'
)

_PRODUCTION_ENV = {
    'SECRET_KEY': _STRONG_SECRET_KEY,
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


def test_debug_boots_with_the_checked_in_dev_secret(tmp_path):
    # .env ships SECRET_KEY=change_me with DEBUG=True: weak keys are a
    # production problem only, local development keeps working.
    _assert_boots(tmp_path, {'SECRET_KEY': 'change_me', 'DEBUG': 'True'})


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
        ('FRONTEND_URL', 'FRONTEND_URL must be set'),
        ('CORS_ALLOWED_ORIGINS', 'CORS_ALLOWED_ORIGINS must be set'),
        ('DB_NAME', 'DB_NAME must be set'),
        ('REDIS_HOST', 'REDIS_HOST must be set'),
        ('PAYMENT_HOST', 'PAYMENT_HOST must be set'),
        ('MPESA_CONSUMER_KEY', 'M-Pesa is not configured'),
        ('MPESA_CONSUMER_SECRET', 'M-Pesa is not configured'),
        ('MPESA_PASSKEY', 'M-Pesa is not configured'),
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
        {'SECRET_KEY': 'test', 'DEBUG': 'True', 'MPESA_ENVIRONMENT': ''},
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
    assert _social_links(tmp_path, {'SECRET_KEY': 'test', 'DEBUG': 'True'}) == {}


def test_social_links_can_come_from_env(tmp_path):
    links = {'github': 'https://github.com/acme'}
    overrides = {
        'SECRET_KEY': 'test',
        'DEBUG': 'True',
        'SOCIAL_LINKS': json.dumps(links),
    }
    assert _social_links(tmp_path, overrides) == links


@pytest.mark.parametrize('value', ['not-json', '["https://example.com"]'])
def test_social_links_must_be_a_json_object(tmp_path, value):
    overrides = {'SECRET_KEY': 'test', 'DEBUG': 'True', 'SOCIAL_LINKS': value}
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


_CONSOLE_EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
_SMTP_EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
_EMAIL_CREDENTIALS = ('EMAIL_HOST_USER', 'EMAIL_HOST_PASSWORD')


def _email_settings(tmp_path, overrides):
    code = (
        'import json\n'
        'import students.settings as s\n'
        'print(json.dumps({\n'
        "    'backend': s.EMAIL_BACKEND,\n"
        "    'user': s.EMAIL_HOST_USER,\n"
        "    'password': s.EMAIL_HOST_PASSWORD,\n"
        "    'host': getattr(s, 'EMAIL_HOST', None),\n"
        "    'port': getattr(s, 'EMAIL_PORT', None),\n"
        "    'use_tls': getattr(s, 'EMAIL_USE_TLS', None),\n"
        '}))\n'
    )
    result = _run_settings_code(tmp_path, overrides, code)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_email_backend_is_console_without_credentials(tmp_path):
    email = _email_settings(tmp_path, {'SECRET_KEY': 'test', 'DEBUG': 'True'})
    assert email['backend'] == _CONSOLE_EMAIL_BACKEND
    assert email['user'] is None
    assert email['password'] is None
    # Never SMTP with empty credentials: the SMTP host is only set when both
    # credentials are present.
    assert email['host'] is None


@pytest.mark.parametrize('name', _EMAIL_CREDENTIALS)
def test_email_backend_falls_back_to_console_with_partial_credentials(tmp_path, name):
    email = _email_settings(
        tmp_path, {'SECRET_KEY': 'test', 'DEBUG': 'True', name: 'only-one-set'}
    )
    assert email['backend'] == _CONSOLE_EMAIL_BACKEND
    assert email['host'] is None


def test_email_backend_falls_back_to_console_with_empty_credentials(tmp_path):
    overrides = {
        'SECRET_KEY': 'test',
        'DEBUG': 'True',
        'EMAIL_HOST_USER': '',
        'EMAIL_HOST_PASSWORD': '',
    }
    email = _email_settings(tmp_path, overrides)
    assert email['backend'] == _CONSOLE_EMAIL_BACKEND
    assert email['host'] is None


def test_email_backend_uses_smtp_when_both_credentials_are_set(tmp_path):
    overrides = {
        'SECRET_KEY': 'test',
        'DEBUG': 'True',
        'EMAIL_HOST_USER': 'sender@example.com',
        'EMAIL_HOST_PASSWORD': 'test-app-password',
    }
    email = _email_settings(tmp_path, overrides)
    assert email['backend'] == _SMTP_EMAIL_BACKEND
    assert email['user'] == 'sender@example.com'
    assert email['password'] == 'test-app-password'
    assert email['host'] == 'smtp.gmail.com'
    assert email['port'] == 587
    assert email['use_tls'] is True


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
    # README step: copy .env.example and replace the SECRET_KEY placeholder.
    values = _parse_env_file(BASE_DIR / '.env.example')
    values['SECRET_KEY'] = 'dev-secret'
    assert values['DEBUG'] == 'True'
    _assert_boots(tmp_path, values)


def test_production_env_example_is_complete(tmp_path):
    # Fill the secrets an operator must provide; everything else must already
    # be present in the template for a production boot to succeed.
    values = _parse_env_file(BASE_DIR / '.env.production.example')
    values.update({
        'SECRET_KEY': _STRONG_SECRET_KEY,
        'MPESA_CONSUMER_KEY': 'prod-consumer-key',
        'MPESA_CONSUMER_SECRET': 'prod-consumer-secret',
        'MPESA_PASSKEY': 'prod-passkey',
    })
    assert values['DEBUG'] == 'False'
    _assert_boots(tmp_path, values)


# Guard against committed credentials coming back (see
# docs/security/email-credential-rotation.md). Assignments of these names must
# be environment reads; a quoted literal or any other expression fails.
_EMAIL_CREDENTIAL_ASSIGNMENT = re.compile(
    r'^\s*(?P<name>EMAIL_HOST_USER|EMAIL_HOST_PASSWORD)\s*=\s*(?P<value>.*)$'
)
_ENV_READ_PREFIXES = ('os.getenv(', 'os.environ.get(', 'os.environ[')


def test_settings_read_email_credentials_from_the_environment_only():
    settings_file = BASE_DIR / 'students' / 'settings.py'
    offenders = []
    env_reads = set()
    for number, line in enumerate(
        settings_file.read_text(encoding='utf-8').splitlines(), 1
    ):
        match = _EMAIL_CREDENTIAL_ASSIGNMENT.match(line)
        if not match:
            continue
        if match.group('value').lstrip().startswith(_ENV_READ_PREFIXES):
            env_reads.add(match.group('name'))
        else:
            offenders.append(f'{settings_file.name}:{number} ({match.group("name")})')
    assert not offenders, 'email credentials must come from the env: ' + ', '.join(
        offenders
    )
    assert env_reads == set(_EMAIL_CREDENTIALS)


@pytest.mark.parametrize('template', ['.env.example', '.env.production.example'])
def test_env_templates_never_ship_email_credentials(template):
    values = _parse_env_file(BASE_DIR / template)
    for name in _EMAIL_CREDENTIALS:
        assert values.get(name, '') == '', f'{template} must keep {name} empty'
