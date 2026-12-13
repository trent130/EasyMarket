"""Auth fails closed (HTTP 503) when the security cache is unavailable.

Policy: docs/operations.md ("Redis outage"). Sessions stay in the database,
so an outage never signs users out; only state that cannot be safely
recomputed (lockout, 2FA challenges, TOTP replay guard) refuses the request.
"""
import pyotp
import pytest
import redis
from django.conf import settings as django_settings
from django.core.cache import caches

from users.models import CustomUser, Student
from users.utils import lockout
from users.utils import two_factor as tf_utils
from users.utils.security_cache import AuthBackendUnavailable

pytestmark = pytest.mark.django_db

PASSWORD = 'StrongPass1!'


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


def break_security_cache(monkeypatch):
    """Make the security cache raise like an unreachable Redis."""
    def unavailable(*args, **kwargs):
        raise redis.exceptions.ConnectionError('redis is down')

    security = caches['security']
    for method in ('get', 'set', 'add', 'incr', 'delete', 'delete_many'):
        monkeypatch.setattr(security, method, unavailable)
    return security


@pytest.fixture
def cache_down(monkeypatch):
    return break_security_cache(monkeypatch)


def make_user(email='outage@example.com', username='outage', enable_2fa=False):
    user = CustomUser.objects.create_user(
        email=email, username=username, password=PASSWORD, user_type='student'
    )
    student = Student.objects.get(user=user)
    if enable_2fa:
        student.set_totp_secret(pyotp.random_base32())
        student.two_factor_enabled = True
        student.save()
    return user, student


class TestEndpointsReturn503:
    def test_signin_fails_closed(self, client, cache_down):
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'someone', 'password': 'wrong'},
            content_type='application/json',
        )
        assert resp.status_code == 503
        assert 'temporarily unavailable' in resp.json()['error']

    def test_token_obtain_fails_closed(self, client, cache_down):
        resp = client.post(
            '/api/users/auth/token/',
            {'email': 'someone@example.com', 'password': 'wrong'},
            content_type='application/json',
        )
        assert resp.status_code == 503

    def test_challenge_lookup_fails_closed(self, client, monkeypatch):
        user, _ = make_user(enable_2fa=True)
        challenge = tf_utils.create_challenge_token(user)

        break_security_cache(monkeypatch)
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': '123456'},
            content_type='application/json',
        )
        assert resp.status_code == 503


class TestUtilitiesFailClosed:
    def test_creating_a_challenge_fails_closed(self, cache_down):
        user, _ = make_user()

        with pytest.raises(AuthBackendUnavailable):
            tf_utils.create_challenge_token(user)

    def test_consuming_a_challenge_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            tf_utils.consume_challenge_token('some-jti')

    def test_lockout_check_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            lockout.is_locked_out('auth-lockout:1.2.3.4:user:1')

    def test_recording_a_failure_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            lockout.record_failure('auth-lockout:1.2.3.4:user:1')

    def test_totp_replay_guard_fails_closed(self, cache_down):
        _, student = make_user(enable_2fa=True)
        secret = student.get_totp_secret()

        with pytest.raises(AuthBackendUnavailable):
            tf_utils.consume_totp(student, pyotp.TOTP(secret).now())

    def test_missing_security_alias_fails_closed(self, settings):
        # No silent fallback to the best-effort default cache.
        settings.CACHES = {
            'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'},
        }

        with pytest.raises(AuthBackendUnavailable):
            lockout.is_locked_out('auth-lockout:1.2.3.4:user:1')

    def test_programming_errors_are_not_masked_as_503(self, monkeypatch):
        def broken(*args, **kwargs):
            raise AttributeError('bug in caller')

        monkeypatch.setattr(caches['security'], 'get', broken)

        with pytest.raises(AttributeError):
            lockout.is_locked_out('auth-lockout:1.2.3.4:user:1')


class TestSessionsSurviveOutage:
    def test_sessions_are_database_backed(self):
        assert django_settings.SESSION_ENGINE == 'django.contrib.sessions.backends.db'

    def test_session_roundtrip_does_not_need_cache(self, cache_down):
        from django.contrib.sessions.backends.db import SessionStore

        store = SessionStore()
        store['key'] = 'value'
        store.save()

        reloaded = SessionStore(session_key=store.session_key)
        assert reloaded['key'] == 'value'
