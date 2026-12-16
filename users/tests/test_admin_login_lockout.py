"""Regression tests for the lockout on the Django admin login.

``/admin/login/`` authenticates through ``AdminSite.login`` directly, so it
must apply the same cache-backed failure accounting as the JWT endpoints or
staff passwords can be guessed there forever.
"""
import pyotp
import pytest
import redis
from django.core.cache import caches
from django.test import RequestFactory

from tests.factories import CustomUserFactory
from users.admin_login import LOCKOUT_MESSAGE, ip_lockout_key
from users.utils.lockout import account_lockout_key, is_locked_out

pytestmark = pytest.mark.django_db

PASSWORD = 'testpass123'
ADMIN_LOGIN_URL = '/admin/login/'
SIGNIN_URL = '/api/users/auth/signin/'


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


def make_staff(**kwargs):
    return CustomUserFactory(is_staff=True, **kwargs)


def admin_login(client, username, password, **extra):
    """POST the admin login form the way the browser does (with ``next``)."""
    data = {'username': username, 'password': password, 'next': '/admin/'}
    data.update(extra.pop('data', {}))
    return client.post(ADMIN_LOGIN_URL, data, **extra)


def api_signin(client, identifier, password):
    return client.post(
        SIGNIN_URL,
        {'username_or_email': identifier, 'password': password},
        content_type='application/json',
    )


def wrong_totp(secret):
    totp = pyotp.TOTP(secret)
    candidate = '000000'
    while totp.verify(candidate, valid_window=1):
        candidate = f'{int(candidate) + 1:06d}'
    return candidate


def break_security_cache(monkeypatch):
    def unavailable(*args, **kwargs):
        raise redis.exceptions.ConnectionError('redis is down')

    security = caches['security']
    for method in ('get', 'set', 'add', 'incr', 'delete', 'delete_many'):
        monkeypatch.setattr(security, method, unavailable)


class TestAdminLoginLockout:
    def test_repeated_failures_lock_the_admin_login(self, client):
        user = make_staff()

        for _ in range(5):
            resp = admin_login(client, user.username, 'wrong-password')
            assert resp.status_code == 200

        # The correct password is refused before it is checked.
        resp = admin_login(client, user.username, PASSWORD)
        assert resp.status_code == 429
        assert LOCKOUT_MESSAGE in resp.content.decode()
        assert '_auth_user_id' not in client.session

    def test_admin_failures_lock_the_api(self, client):
        user = make_staff()

        for _ in range(5):
            admin_login(client, user.username, 'wrong-password')

        resp = api_signin(client, user.username, PASSWORD)
        assert resp.status_code == 429

    def test_api_lockout_blocks_the_admin_login(self, client):
        user = make_staff()

        for _ in range(5):
            resp = api_signin(client, user.username, 'wrong-password')
            assert resp.status_code == 400

        resp = admin_login(client, user.username, PASSWORD)
        assert resp.status_code == 429

    def test_email_and_username_share_the_account_bucket(self, client):
        user = make_staff()
        request = RequestFactory().post(ADMIN_LOGIN_URL, REMOTE_ADDR='127.0.0.1')
        assert account_lockout_key(request, user.email) == account_lockout_key(
            request, user.username
        )

        for _ in range(5):
            admin_login(client, user.email, 'wrong-password')

        resp = admin_login(client, user.username, PASSWORD)
        assert resp.status_code == 429

    def test_correct_password_still_logs_in_when_not_locked(self, client):
        user = make_staff()

        resp = admin_login(client, user.username, PASSWORD)

        assert resp.status_code == 302
        assert resp.url == '/admin/'
        assert client.get('/admin/').status_code == 200

    def test_successful_login_clears_the_failures(self, client):
        user = make_staff()
        for _ in range(4):
            admin_login(client, user.username, 'wrong-password')

        assert admin_login(client, user.username, PASSWORD).status_code == 302

        # The count restarted: one more failure is a form error, not a 429.
        resp = admin_login(client, user.username, 'wrong-password')
        assert resp.status_code == 200

    def test_ip_bucket_catches_rotating_identifiers(self, client):
        victim = make_staff()

        for i in range(5):
            resp = admin_login(
                client, f'ghost{i}', 'wrong-password', REMOTE_ADDR='10.9.8.7'
            )
            assert resp.status_code == 200

        request = RequestFactory().post(ADMIN_LOGIN_URL, REMOTE_ADDR='10.9.8.7')
        assert is_locked_out(ip_lockout_key(request)) is True

        resp = admin_login(client, victim.username, PASSWORD, REMOTE_ADDR='10.9.8.7')
        assert resp.status_code == 429

        # Another IP has its own buckets.
        resp = admin_login(client, victim.username, PASSWORD, REMOTE_ADDR='10.9.8.8')
        assert resp.status_code == 302

    def test_cache_outage_fails_closed(self, client, monkeypatch):
        user = make_staff()
        break_security_cache(monkeypatch)

        resp = admin_login(client, user.username, PASSWORD)

        assert resp.status_code == 503
        assert 'temporarily unavailable' in resp.content.decode()


class TestTwoFactorFlowUnchanged:
    def _staff_with_2fa(self):
        secret = pyotp.random_base32()
        user = make_staff()
        user.set_totp_secret(secret)
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_secret', 'two_factor_enabled'])
        return user, secret

    def test_2fa_staff_login_reaches_the_challenge_and_unlocks_admin(self, client):
        user, secret = self._staff_with_2fa()

        assert admin_login(client, user.username, PASSWORD).status_code == 302

        resp = client.get('/admin/')
        assert resp.status_code == 302
        assert '/2fa/challenge/' in resp.url

        resp = client.post(
            '/2fa/challenge/', {'code': pyotp.TOTP(secret).now(), 'next': '/admin/'}
        )
        assert resp.status_code == 302
        assert resp.url == '/admin/'
        assert client.get('/admin/').status_code == 200

    def test_2fa_password_success_keeps_the_shared_bucket(self, client):
        user, secret = self._staff_with_2fa()
        for _ in range(4):
            admin_login(client, user.username, 'wrong-password')

        # The first factor passed but the bucket is not cleared: the next 2FA
        # failure exhausts the shared budget.
        assert admin_login(client, user.username, PASSWORD).status_code == 302

        resp = client.post(
            '/2fa/challenge/', {'code': wrong_totp(secret), 'next': '/admin/'}
        )
        assert resp.status_code == 200
        assert 'Invalid authentication code.' in resp.content.decode()

        resp = client.post(
            '/2fa/challenge/', {'code': pyotp.TOTP(secret).now(), 'next': '/admin/'}
        )
        assert resp.status_code == 200
        assert 'Too many failed attempts' in resp.content.decode()
