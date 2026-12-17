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
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from users.models import CustomUser
from users.utils import lockout
from users.utils import sessions as session_utils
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
    if enable_2fa:
        user.set_totp_secret(pyotp.random_base32())
        user.two_factor_enabled = True
        user.save()
    return user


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

    def test_refresh_redemption_fails_closed(self, client, cache_down):
        user = make_user()
        refresh = RefreshToken.for_user(user)
        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': str(refresh)},
            content_type='application/json',
        )
        assert resp.status_code == 503

    def test_challenge_lookup_fails_closed(self, client, monkeypatch):
        user = make_user(enable_2fa=True)
        challenge = tf_utils.create_challenge_token(user)

        break_security_cache(monkeypatch)
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': '123456'},
            content_type='application/json',
        )
        assert resp.status_code == 503


class TestUtilitiesFailClosed:
    def test_checking_an_access_token_revocation_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            session_utils.is_access_token_revoked('some-jti')

    def test_recording_an_access_token_revocation_fails_closed(self, cache_down):
        user = make_user()
        with pytest.raises(AuthBackendUnavailable):
            session_utils.revoke_access_token(AccessToken.for_user(user))

    def test_checking_a_session_revocation_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            session_utils.is_session_revoked(1)

    def test_recording_a_session_revocation_fails_closed(self, cache_down):
        with pytest.raises(AuthBackendUnavailable):
            session_utils.revoke_session_access(1)

    def test_authenticated_request_fails_closed(self, client, cache_down):
        # The revocation check cannot be read: refuse instead of trusting it.
        user = make_user()
        resp = client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}',
        )
        assert resp.status_code == 503

    def test_logout_fails_closed_and_leaves_the_refresh_token_valid(
        self, client, cache_down
    ):
        # The access-token revocation cannot be recorded, so logout must not
        # pretend it succeeded - and it must not half-apply by blacklisting
        # the refresh token.
        user = make_user()
        refresh = RefreshToken.for_user(user)
        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': str(refresh)},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}',
        )
        assert resp.status_code == 503
        assert not BlacklistedToken.objects.filter(token__jti=refresh['jti']).exists()

    @pytest.mark.django_db(transaction=True)
    def test_websocket_auth_rejects_cleanly(self, cache_down):
        # A token-bearing WS handshake during an outage resolves to an
        # anonymous user (the consumer closes 4403) instead of raising
        # AuthBackendUnavailable out of the middleware.
        from asgiref.sync import async_to_sync

        from students.authentication import get_user_from_token

        user = make_user()

        resolved = async_to_sync(get_user_from_token)(str(AccessToken.for_user(user)))

        assert resolved.is_authenticated is False

    def test_creating_a_challenge_fails_closed(self, cache_down):
        user = make_user()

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
        user = make_user(enable_2fa=True)
        secret = user.get_totp_secret()

        with pytest.raises(AuthBackendUnavailable):
            tf_utils.consume_totp(user, pyotp.TOTP(secret).now())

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
