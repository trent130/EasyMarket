"""Regression tests for the hardened authentication / 2FA flows."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pyotp
import pytest
from django.contrib.auth.hashers import identify_hasher, make_password
from django.core import signing
from django.core.cache import cache, caches
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from tests.factories import CustomUserFactory
from users import views as user_views
from users.authentication import EmailOrUsernameModelBackend
from users.models import CustomUser, Student, UserSession
from users.utils import sessions as session_utils
from users.utils import two_factor as tf_utils
from users.utils.lockout import (
    account_lockout_key,
    client_ip,
    lockout_key,
    user_lockout_key,
)

pytestmark = pytest.mark.django_db

PASSWORD = 'StrongPass1!'


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    """Keep password hashing cheap; production hashers stay untouched."""
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


def make_student(email='student@example.com', username='student', enable_2fa=False, secret=None):
    user = CustomUser.objects.create_user(
        email=email, username=username, first_name='Stu', password=PASSWORD,
        user_type='student',
    )
    student = Student.objects.get(user=user)
    if secret or enable_2fa:
        secret = secret or pyotp.random_base32()
        user.set_totp_secret(secret)
        user.two_factor_enabled = enable_2fa
        user.save()
    return student


def access_for(user, two_factor=False):
    token = AccessToken.for_user(user)
    token['token_version'] = user.token_version
    token['2fa'] = two_factor
    return str(token)


def auth_headers(user, two_factor=False):
    return {'HTTP_AUTHORIZATION': f'Bearer {access_for(user, two_factor)}'}


def wrong_totp(secret):
    totp = pyotp.TOTP(secret)
    candidate = '000000'
    while totp.verify(candidate, valid_window=1):
        candidate = f'{int(candidate) + 1:06d}'
    return candidate


def challenge_for(client, student):
    resp = client.post(
        '/api/users/auth/signin/',
        {'username_or_email': student.user.username, 'password': PASSWORD},
        content_type='application/json',
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data['requires_2fa'] is True
    return data['challenge_token']


# --- 1. 2FA enforced at token issuance --------------------------------------

class TestLoginEnforcement:
    def test_signin_requires_2fa_and_issues_no_jwts(self, client):
        student = make_student(enable_2fa=True)

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['requires_2fa'] is True
        assert data['challenge_token']
        assert 'access' not in data and 'refresh' not in data
        assert not UserSession.objects.filter(user=student.user).exists()
        assert not OutstandingToken.objects.filter(user=student.user).exists()

    def test_token_endpoint_requires_2fa_and_issues_no_jwts(self, client):
        student = make_student(enable_2fa=True)

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['requires_2fa'] is True
        assert data['challenge_token']
        assert 'access' not in data and 'refresh' not in data
        assert not OutstandingToken.objects.filter(user=student.user).exists()

    def test_signin_without_2fa_issues_tracked_tokens(self, client):
        student = make_student()

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['access'] and data['refresh']
        session = UserSession.objects.get(user=student.user)
        assert session.jti == RefreshToken(data['refresh'])['jti']

    def test_verify_2fa_rejects_client_supplied_secret(self, client):
        server_secret = pyotp.random_base32()
        attacker_secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=server_secret)

        resp = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(attacker_secret).now(), 'secret': attacker_secret},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert resp.status_code == 400

    def test_verify_2fa_accepts_only_server_stored_secret(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)

        resp = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200


# --- 2. No persistent global "verified" flag --------------------------------

class TestNoGlobalVerifiedFlag:
    def test_student_has_no_two_factor_verified_field(self):
        field_names = {f.name for f in Student._meta.get_fields()}
        assert 'two_factor_verified' not in field_names

    def test_enable_2fa_does_not_mark_enabled_before_proof(self, client):
        student = make_student()

        resp = client.post('/api/users/auth/2fa/enable/', **auth_headers(student.user))

        assert resp.status_code == 200
        secret = resp.json()['secret']
        student.user.refresh_from_db()
        assert student.user.two_factor_enabled is False
        assert student.user.get_totp_secret() == secret

        resp = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': wrong_totp(secret)},
            content_type='application/json',
            **auth_headers(student.user),
        )
        assert resp.status_code == 400
        student.user.refresh_from_db()
        assert student.user.two_factor_enabled is False

    def test_verify_2fa_enables_after_valid_proof_and_returns_backup_codes(self, client):
        student = make_student()
        secret = client.post(
            '/api/users/auth/2fa/enable/', **auth_headers(student.user)
        ).json()['secret']

        resp = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body['success'] is True
        assert len(body['backup_codes']) == 8
        assert body['access'] and body['refresh']
        student.user.refresh_from_db()
        assert student.user.two_factor_enabled is True


# --- 3. Backup codes + TOTP secret storage ----------------------------------

class TestSecretAndBackupCodeStorage:
    def test_backup_codes_are_hashed_and_single_use(self):
        student = make_student()
        codes = student.user.generate_backup_codes(count=3)
        student.user.refresh_from_db()

        assert len(student.user.backup_codes) == 3
        for stored in student.user.backup_codes:
            assert stored not in codes
            identify_hasher(stored)  # raises ValueError for plaintext

        assert student.user.verify_backup_code(codes[0]) is True
        assert student.user.verify_backup_code(codes[0]) is False
        student.user.refresh_from_db()
        assert len(student.user.backup_codes) == 2

    def test_wrong_backup_code_does_not_consume(self):
        student = make_student()
        student.user.generate_backup_codes(count=2)
        student.user.refresh_from_db()

        assert student.user.verify_backup_code('WRONG123') is False
        student.user.refresh_from_db()
        assert len(student.user.backup_codes) == 2

    def test_totp_secret_is_encrypted_at_rest(self):
        student = make_student()
        secret = pyotp.random_base32()

        student.user.set_totp_secret(secret)
        student.user.save()
        student.user.refresh_from_db()

        assert student.user.two_factor_secret != secret
        assert secret not in student.user.two_factor_secret
        assert student.user.get_totp_secret() == secret

    def test_legacy_plaintext_secret_still_readable(self):
        student = make_student()
        student.user.two_factor_secret = 'JBSWY3DPEHPK3PXP'

        assert student.user.get_totp_secret() == 'JBSWY3DPEHPK3PXP'


# --- 2FA is available to every role, not just students -----------------------

@pytest.mark.parametrize('user_type', ['admin', 'customer', 'student'])
class TestTwoFactorAvailableToEveryRole:
    def _user(self, user_type):
        return CustomUser.objects.create_user(
            email=f'{user_type}@example.com',
            username=f'{user_type}2fa',
            first_name=user_type.title(),
            password=PASSWORD,
            user_type=user_type,
        )

    def test_enable_verify_disable(self, client, user_type):
        user = self._user(user_type)
        headers = auth_headers(user)

        # Admins and customers have no Student row; 2FA must not need one.
        if user_type != 'student':
            assert not Student.objects.filter(user=user).exists()

        enable = client.post('/api/users/auth/2fa/enable/', **headers)
        assert enable.status_code == 200
        secret = enable.json()['secret']

        status_resp = client.get('/api/users/auth/2fa/status/', **headers)
        assert status_resp.status_code == 200
        assert status_resp.json() == {'two_factor_enabled': False}

        verify = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **headers,
        )
        assert verify.status_code == 200
        user.refresh_from_db()
        assert user.two_factor_enabled is True
        assert len(user.backup_codes) == 8
        assert user.two_factor_created_at is not None
        assert user.two_factor_last_used_at is not None

        # Enabling 2FA revokes the session used to enrol, so the disable proof
        # has to use the token pair returned by verify.
        verified_headers = {
            'HTTP_AUTHORIZATION': f"Bearer {verify.json()['access']}",
        }

        # The verify call consumed the current TOTP (replay guard); clear it
        # so the disable proof can use a code from the same time step.
        caches['security'].clear()
        disable = client.post(
            '/api/users/auth/2fa/disable/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **verified_headers,
        )
        assert disable.status_code == 200
        user.refresh_from_db()
        assert user.two_factor_enabled is False
        assert user.two_factor_secret is None
        assert user.backup_codes == []

    def test_signin_challenge_round_trip(self, client, user_type):
        user = self._user(user_type)
        secret = pyotp.random_base32()
        user.set_totp_secret(secret)
        user.two_factor_enabled = True
        user.save()

        signin = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        assert signin.status_code == 200
        assert signin.json()['requires_2fa'] is True

        solved = client.post(
            '/api/users/auth/2fa/challenge/',
            {
                'challenge_token': signin.json()['challenge_token'],
                'token': pyotp.TOTP(secret).now(),
            },
            content_type='application/json',
        )
        assert solved.status_code == 200
        assert solved.json()['access'] and solved.json()['refresh']


# --- 2FA login challenge ----------------------------------------------------

class TestTwoFactorChallenge:
    def test_challenge_returns_tokens_with_verified_claim(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )

        assert resp.status_code == 200
        data = resp.json()
        assert {'access', 'refresh', 'user_id', 'email', 'username'} <= data.keys()
        assert data['user_id'] == str(student.user.id)
        access = AccessToken(data['access'])
        assert access['2fa'] is True
        assert access['token_version'] == student.user.token_version

    def test_challenge_is_single_use(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        challenge = challenge_for(client, student)
        payload = {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()}

        first = client.post('/api/users/auth/2fa/challenge/', payload, content_type='application/json')
        second = client.post('/api/users/auth/2fa/challenge/', payload, content_type='application/json')

        assert first.status_code == 200
        assert second.status_code == 401

    def test_challenge_rejects_wrong_code(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_challenge_accepts_backup_code_once(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        code = student.user.generate_backup_codes()[0]
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': code},
            content_type='application/json',
        )
        assert resp.status_code == 200

        challenge = challenge_for(client, student)
        reuse = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': code},
            content_type='application/json',
        )
        assert reuse.status_code == 401

    def test_challenge_rejects_tampered_token(self, client):
        student = make_student(enable_2fa=True)
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge[:-2] + 'xx', 'token': '123456'},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_challenge_is_bound_to_user(self, client):
        secret = pyotp.random_base32()
        student = make_student(username='owner', email='owner@example.com', enable_2fa=True, secret=secret)
        other = make_student(username='other', email='other@example.com')
        challenge = challenge_for(client, student)
        payload = signing.loads(challenge, salt=tf_utils.CHALLENGE_SALT)
        # Simulate a cache entry pointing at a different user.
        caches['security'].set(
            f'{tf_utils.CHALLENGE_CACHE_PREFIX}{payload["jti"]}',
            str(other.user.pk),
            tf_utils.CHALLENGE_MAX_AGE,
        )

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_challenge_issued_access_unlocks_protected_endpoint(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        challenge = challenge_for(client, student)

        tokens = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        ).json()

        resp = client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )
        assert resp.status_code == 200


# --- 4. Password reset -----------------------------------------------------

class TestPasswordReset:
    def _set_reset_token(self, user, token='reset-token-123'):
        user.reset_token = token
        user.reset_token_expiry = timezone.now() + timedelta(hours=1)
        user.save(update_fields=['reset_token', 'reset_token_expiry'])
        return token

    def test_requires_password_confirmation(self, client):
        user = CustomUserFactory()
        token = self._set_reset_token(user)

        resp = client.post(
            '/api/users/auth/reset-password/',
            {'token': token, 'new_password': 'VeryStrongPass2!'},
            content_type='application/json',
        )

        assert resp.status_code == 400
        user.refresh_from_db()
        assert user.check_password('testpass123')

    def test_runs_password_validators(self, client):
        user = CustomUserFactory()
        token = self._set_reset_token(user)

        resp = client.post(
            '/api/users/auth/reset-password/',
            {'token': token, 'new_password': 'short', 'confirm_password': 'short'},
            content_type='application/json',
        )

        assert resp.status_code == 400

    def test_reset_revokes_outstanding_jwts(self, client):
        user = CustomUserFactory()
        old_refresh = RefreshToken.for_user(user)
        token = self._set_reset_token(user)

        resp = client.post(
            '/api/users/auth/reset-password/',
            {
                'token': token,
                'new_password': 'VeryStrongPass2!',
                'confirm_password': 'VeryStrongPass2!',
            },
            content_type='application/json',
        )

        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.check_password('VeryStrongPass2!')
        assert user.token_version == 1
        assert BlacklistedToken.objects.filter(token__jti=old_refresh['jti']).exists()

        stale_access = AccessToken.for_user(user)  # version claim defaults to 0
        blocked = client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f'Bearer {stale_access}',
        )
        assert blocked.status_code == 401

        # Reset token cannot be replayed.
        replay = client.post(
            '/api/users/auth/reset-password/',
            {
                'token': token,
                'new_password': 'AnotherPass3!',
                'confirm_password': 'AnotherPass3!',
            },
            content_type='application/json',
        )
        assert replay.status_code == 400

    def _change_password(self, client, user, new_password='VeryStrongPass2!'):
        return client.post(
            '/api/users/auth/change-password/',
            {
                'current_password': PASSWORD,
                'new_password': new_password,
                'confirm_password': new_password,
            },
            content_type='application/json',
            **auth_headers(user),
        )

    def _redeem(self, client, token, new_password='AnotherPass3!'):
        return client.post(
            '/api/users/auth/reset-password/',
            {
                'token': token,
                'new_password': new_password,
                'confirm_password': new_password,
            },
            content_type='application/json',
        )

    def test_change_password_invalidates_outstanding_token(self, client):
        student = make_student()
        user = student.user
        token = self._set_reset_token(user)

        changed = self._change_password(client, user)
        assert changed.status_code == 200

        user.refresh_from_db()
        assert user.reset_token == ''
        assert user.reset_token_expiry is None

        stale = self._redeem(client, token)
        unknown = self._redeem(client, 'never-issued-token')
        assert stale.status_code == unknown.status_code == 400
        assert stale.json() == unknown.json()

        user.reset_token = 'expired-token'
        user.reset_token_expiry = timezone.now() - timedelta(minutes=1)
        user.save(update_fields=['reset_token', 'reset_token_expiry'])
        expired = self._redeem(client, 'expired-token')
        assert expired.status_code == unknown.status_code
        assert expired.json() == unknown.json()

        user.refresh_from_db()
        assert user.check_password('VeryStrongPass2!')

    def test_token_issued_after_password_change_still_works(self, client):
        student = make_student()
        user = student.user
        self._set_reset_token(user, 'pre-change-token')
        assert self._change_password(client, user).status_code == 200

        issued = client.post(
            '/api/users/auth/forgot-password/',
            {'email': user.email},
            content_type='application/json',
        )
        assert issued.status_code == 200
        user.refresh_from_db()
        assert user.reset_token

        resp = self._redeem(client, user.reset_token)
        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.check_password('AnotherPass3!')

    def test_2fa_disable_invalidates_outstanding_token(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        user = student.user
        token = self._set_reset_token(user)

        disabled = client.post(
            '/api/users/auth/2fa/disable/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **auth_headers(user, two_factor=True),
        )
        assert disabled.status_code == 200

        user.refresh_from_db()
        assert user.reset_token == ''
        assert user.reset_token_expiry is None

        stale = self._redeem(client, token)
        unknown = self._redeem(client, 'never-issued-token')
        assert stale.status_code == unknown.status_code == 400
        assert stale.json() == unknown.json()
        user.refresh_from_db()
        assert user.check_password(PASSWORD)


# --- 5. Change password ----------------------------------------------------

class TestChangePassword:
    def _change(self, client, user, **extra):
        payload = {
            'current_password': PASSWORD,
            'new_password': 'VeryStrongPass2!',
            'confirm_password': 'VeryStrongPass2!',
        }
        payload.update(extra.pop('payload', {}))
        return client.post(
            '/api/users/auth/change-password/',
            payload,
            content_type='application/json',
            **auth_headers(user),
            **extra,
        )

    def test_validates_new_password(self, client):
        student = make_student()
        resp = self._change(client, student.user, payload={
            'new_password': 'short', 'confirm_password': 'short',
        })
        assert resp.status_code == 400

    def test_requires_confirmation(self, client):
        student = make_student()
        resp = self._change(client, student.user, payload={'confirm_password': 'Different1!'})
        assert resp.status_code == 400

    def test_revokes_all_sessions_and_returns_fresh_tokens(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        other = RefreshToken.for_user(student.user)
        UserSession.objects.create(user=student.user, jti=current['jti'])
        UserSession.objects.create(user=student.user, jti=other['jti'])
        old_access = access_for(student.user)

        resp = self._change(client, student.user, HTTP_X_REFRESH_TOKEN=str(current))

        assert resp.status_code == 200
        body = resp.json()
        assert body['access'] and body['refresh']
        assert BlacklistedToken.objects.filter(token__jti=current['jti']).exists()
        assert BlacklistedToken.objects.filter(token__jti=other['jti']).exists()
        student.user.refresh_from_db()
        assert student.user.token_version == 1
        # Old access tokens are dead immediately, the returned one works.
        blocked = client.get('/api/users/auth/me/', HTTP_AUTHORIZATION=f'Bearer {old_access}')
        assert blocked.status_code == 401
        fresh = client.get('/api/users/auth/me/', HTTP_AUTHORIZATION=f"Bearer {body['access']}")
        assert fresh.status_code == 200

    def test_without_refresh_header_revokes_everything(self, client):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        UserSession.objects.create(user=student.user, jti=refresh['jti'])

        resp = self._change(client, student.user)

        assert resp.status_code == 200
        student.user.refresh_from_db()
        assert student.user.token_version == 1
        assert BlacklistedToken.objects.filter(token__jti=refresh['jti']).exists()
        assert UserSession.objects.get(jti=refresh['jti']).is_active is False

    def test_foreign_refresh_header_does_not_prevent_revocation(self, client):
        student = make_student()
        own = RefreshToken.for_user(student.user)
        foreign = RefreshToken.for_user(CustomUserFactory())

        resp = self._change(client, student.user, HTTP_X_REFRESH_TOKEN=str(foreign))

        assert resp.status_code == 200
        student.user.refresh_from_db()
        assert student.user.token_version == 1
        assert BlacklistedToken.objects.filter(token__jti=own['jti']).exists()


# --- 6. Throttling and lockout ---------------------------------------------

class TestThrottlingAndLockout:
    def test_views_do_not_build_a_redis_client_at_import(self):
        assert 'redis_client' not in vars(user_views)

    def test_cache_rate_limit(self):
        for _ in range(user_views.RATE_LIMIT_MAX_REQUESTS):
            assert user_views.rate_limit('limit@example.com') is True
        assert user_views.rate_limit('limit@example.com') is False

    def test_signin_lockout_after_repeated_failures(self, client):
        student = make_student()

        for _ in range(5):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_lockout_bucket_is_shared_between_username_and_email(self, client):
        cache.clear()
        student = make_student(email='split@example.com', username='splituser')

        # Alternate the two spellings: together they must exhaust one budget.
        for i in range(5):
            identifier = student.user.username if i % 2 == 0 else student.user.email
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': identifier, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_signin_failures_lock_the_token_endpoint_for_the_same_account(self, client):
        cache.clear()
        student = make_student(email='shared@example.com', username='shareduser')

        for _ in range(5):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.username, 'password': 'wrong-password'},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_padded_email_failures_share_the_exact_email_bucket(self, client):
        cache.clear()
        student = make_student(email='padded@example.com', username='paddeduser')

        # DRF trims the field before authenticating, so the padded spelling
        # checks the same account and must spend the same attempt budget.
        for _ in range(5):
            resp = client.post(
                '/api/users/auth/signin/',
                {
                    'username_or_email': f'  {student.user.email}  ',
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_view_username_rotation_does_not_bypass_lockout(self, client):
        cache.clear()
        student = make_student(email='rotate@example.com', username='rotateuser')

        # The token endpoint authenticates on the email field. A rotating
        # extra `username` must not steer failures to a decoy bucket.
        for i in range(5):
            resp = client.post(
                '/api/users/auth/token/',
                {
                    'username': f'decoy-{i}',
                    'email': student.user.email,
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_view_email_rotation_does_not_lock_the_constant_username(self, client):
        cache.clear()
        student = make_student(email='steady@example.com', username='steadyuser')

        # Authentication uses the email; rotating it must not punish the
        # account named by the constant `username` field.
        for i in range(5):
            resp = client.post(
                '/api/users/auth/token/',
                {
                    'username': student.user.username,
                    'email': f'decoy-{i}@example.com',
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200

    def test_challenge_failures_lock_signin_for_the_same_account(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='share2fa@example.com', username='share2fa',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)

        for _ in range(5):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_password_success_does_not_reset_challenge_failures(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='keepcount@example.com', username='keepcount',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        # A correct password is only the first factor: it must not clear the
        # shared bucket.
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        challenge = resp.json()['challenge_token']

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        # Fifth failure locked it: even the valid code is refused now.
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_success_does_not_reset_challenge_failures(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='keepcount2@example.com', username='keepcount2',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        challenge = resp.json()['challenge_token']

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_challenge_clears_failures_only_after_it_is_consumed(self, client, monkeypatch):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='order@example.com', username='orderuser',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        # Simulate losing the single-use race: the code verifies but the
        # challenge cannot be claimed.
        with monkeypatch.context() as m:
            m.setattr(user_views, 'consume_challenge_token', lambda jti: False)
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
                content_type='application/json',
            )
        assert resp.status_code == 401
        assert resp.json()['error'] == 'Challenge already used'

        # The four earlier failures survived: the fifth one locks the account.
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_challenge_success_clears_the_shared_bucket(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='cleared@example.com', username='cleareduser',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 200

        # Count restarted at 1, so this is a 400, not a lockout. A second
        # failure must also be a 400: if the bucket had not been cleared, the
        # first one would have locked it and this one would be 429.
        for _ in range(2):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

    def test_password_success_clears_when_2fa_is_disabled(self, client):
        cache.clear()
        student = make_student(email='clear@example.com', username='clearuser')
        for _ in range(4):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.username, 'password': 'wrong-password'},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200

        # Count restarted at 1, so this is a 400, not a lockout.
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': 'wrong-password'},
            content_type='application/json',
        )
        assert resp.status_code == 400

    def test_signin_is_throttled_per_ip(self, client):
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_forgot_password_throttled(self, client):
        for _ in range(5):
            resp = client.post(
                '/api/users/auth/forgot-password/',
                {'email': 'nobody@example.com'},
                content_type='application/json',
            )
            assert resp.status_code == 200
        resp = client.post(
            '/api/users/auth/forgot-password/',
            {'email': 'nobody@example.com'},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_signin_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_signup_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for _ in range(10):
            resp = client.post(
                '/api/users/auth/signup/',
                {},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signup/',
            {},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_forgot_password_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(5):
            resp = client.post(
                '/api/users/auth/forgot-password/',
                {'email': f'ghost{i}@example.com'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 200
        resp = client.post(
            '/api/users/auth/forgot-password/',
            {'email': 'ghost5@example.com'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_two_factor_challenge_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': f'not-a-challenge-{i}', 'token': '123456'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': 'not-a-challenge-10', 'token': '123456'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_token_endpoint_still_throttles_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/token/',
                {'email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/token/',
            {'email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429


# --- 7. Logout / session termination ---------------------------------------

class TestSessionRevocation:
    def _signin(self, client, student):
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        return resp.json()

    def test_refresh_rotation_updates_tracked_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(tokens['refresh'])['jti'])
        stale = timezone.now() - timedelta(days=5)
        UserSession.objects.filter(pk=session.pk).update(last_active=stale)

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 200
        new_refresh = resp.json()['refresh']
        session.refresh_from_db()
        assert session.jti == RefreshToken(new_refresh)['jti']
        # Rotation writes last_active explicitly (auto_now is bypassed by update()).
        assert session.last_active > stale

    def test_signout_blacklists_rotated_refresh_token(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        ).json()['refresh']
        rotated_jti = RefreshToken(rotated)['jti']

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': rotated},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        assert BlacklistedToken.objects.filter(token__jti=rotated_jti).exists()
        assert UserSession.objects.filter(jti=rotated_jti, is_active=True).count() == 0

    def test_signout_revokes_the_access_token_used(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        headers = {'HTTP_AUTHORIZATION': f"Bearer {tokens['access']}"}

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
            **headers,
        )

        assert resp.status_code == 200
        # The access token used for logout is dead even though it has not expired.
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_signout_without_refresh_still_revokes_the_access_token(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        headers = {'HTTP_AUTHORIZATION': f"Bearer {tokens['access']}"}

        resp = client.post(
            '/api/users/auth/logout/', content_type='application/json', **headers
        )

        assert resp.status_code == 200
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_signout_keeps_other_sessions_of_the_same_user(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': first['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )

        assert resp.status_code == 200
        # Revocation is targeted: the other session's access token still works.
        resp = client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {second['access']}",
        )
        assert resp.status_code == 200

    def test_signout_revokes_sibling_access_tokens_of_the_same_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        ).json()
        sibling_headers = {'HTTP_AUTHORIZATION': f"Bearer {rotated['access']}"}
        assert client.patch(
            '/api/users/auth/me/',
            {'first_name': 'Zed'},
            content_type='application/json',
            **sibling_headers,
        ).status_code == 200

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        # The rotated access token shares the logged-out session's sid.
        assert client.get('/api/users/auth/me/', **sibling_headers).status_code == 401
        assert client.patch(
            '/api/users/auth/me/',
            {'first_name': 'Post'},
            content_type='application/json',
            **sibling_headers,
        ).status_code == 401

    def test_signout_without_refresh_revokes_the_whole_session(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': first['refresh']},
            content_type='application/json',
        ).json()

        resp = client.post(
            '/api/users/auth/logout/',
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )

        assert resp.status_code == 200
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {rotated['access']}",
        ).status_code == 401
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
        ).status_code == 401
        # Other sessions of the same user are still valid.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {second['access']}",
        ).status_code == 200

    def test_signout_ignores_another_accounts_refresh_token(self, client):
        student = make_student()
        other = make_student(email='other@example.com', username='otherstudent')
        tokens = self._signin(client, student)
        other_tokens = self._signin(client, other)

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': other_tokens['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        assert not BlacklistedToken.objects.filter(
            token__jti=RefreshToken(other_tokens['refresh'])['jti']
        ).exists()
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {other_tokens['access']}",
        ).status_code == 200

    def test_signout_with_a_legacy_token_without_sid(self, client):
        student = make_student()
        # Tokens minted before ``sid`` existed carry no session claim.
        legacy = AccessToken.for_user(student.user)
        legacy['token_version'] = student.user.token_version
        headers = {'HTTP_AUTHORIZATION': f'Bearer {legacy}'}

        resp = client.post(
            '/api/users/auth/logout/', content_type='application/json', **headers
        )

        assert resp.status_code == 200
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_expired_access_token_is_not_recorded(self):
        token = AccessToken()
        token.set_exp(lifetime=timedelta(seconds=-1))
        jti = token['jti']

        session_utils.revoke_access_token(token)

        assert session_utils.is_access_token_revoked(jti) is False

    def test_sub_second_access_token_is_still_recorded(self, monkeypatch):
        # simplejwt truncates ``exp`` to whole seconds, so a real 900 ms token
        # can already be expired depending on the clock fraction. Freeze the
        # clock and set a sub-second remaining lifetime to pin the rounding.
        now = timezone.now()
        monkeypatch.setattr(
            session_utils, 'timezone', SimpleNamespace(now=lambda: now)
        )
        token = AccessToken()
        token['exp'] = now.timestamp() + 0.4

        session_utils.revoke_access_token(token)

        assert session_utils.is_access_token_revoked(token['jti']) is True

    def test_list_sessions_delete_without_header_blacklists_nothing(self, client):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])

        resp = client.delete('/api/users/auth/sessions/', **auth_headers(student.user))

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True
        assert not BlacklistedToken.objects.filter(token__jti=refresh['jti']).exists()

    def test_list_sessions_delete_with_header_keeps_current(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        other = RefreshToken.for_user(student.user)
        UserSession.objects.create(user=student.user, jti=current['jti'])
        UserSession.objects.create(user=student.user, jti=other['jti'])

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        assert UserSession.objects.get(jti=current['jti']).is_active is True
        assert UserSession.objects.get(jti=other['jti']).is_active is False
        assert BlacklistedToken.objects.filter(token__jti=other['jti']).exists()


    def test_list_sessions_flags_the_current_one_and_hides_inactive(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        other = RefreshToken.for_user(student.user)
        inactive = RefreshToken.for_user(student.user)
        UserSession.objects.create(
            user=student.user, jti=current['jti'], ip_address='10.0.0.1'
        )
        UserSession.objects.create(user=student.user, jti=other['jti'])
        UserSession.objects.create(
            user=student.user, jti=inactive['jti'], is_active=False
        )

        resp = client.get(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        rows = resp.json()
        assert len(rows) == 2
        current_rows = [row for row in rows if row['is_current']]
        assert len(current_rows) == 1
        assert current_rows[0]['ip_address'] == '10.0.0.1'

    def test_terminate_a_specific_session_blacklists_it(self, client):
        student = make_student()
        other = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=other['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        session.refresh_from_db()
        assert session.is_active is False
        assert BlacklistedToken.objects.filter(token__jti=other['jti']).exists()

    def test_cannot_terminate_the_current_session(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=current['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True

    def test_cannot_terminate_the_current_session_by_its_access_token(self, client):
        student = make_student()
        current = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(current['refresh'])['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        )

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True

    def test_cannot_terminate_another_users_session(self, client):
        student = make_student()
        other_student = make_student(email='other@example.com', username='other')
        session = UserSession.objects.create(
            user=other_student.user,
            jti=RefreshToken.for_user(other_student.user)['jti'],
        )

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 404
        session.refresh_from_db()
        assert session.is_active is True

    def test_terminating_a_session_revokes_its_access_token(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])
        # Access tokens are tagged with the tracked session they belong to.
        assert AccessToken(victim['access'])['sid'] == str(session.id)

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        # The access token is stateless and unexpired, but its session is dead.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {victim['access']}",
        ).status_code == 401
        # Positive control: the caller's session is untouched.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        ).status_code == 200
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': caller['refresh']},
            content_type='application/json',
        ).status_code == 200

    def test_terminating_all_other_sessions_revokes_their_access_tokens(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)
        current = self._signin(client, student)

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=current['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        )

        assert resp.status_code == 200
        for tokens in (first, second):
            assert client.get(
                '/api/users/auth/me/',
                HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
            ).status_code == 401
        # Positive control: the session that requested the bulk termination lives.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        ).status_code == 200

    def test_terminated_session_cannot_refresh(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])

        client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': victim['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_termination_after_rotation_revokes_the_refreshed_access_token(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': victim['refresh']},
            content_type='application/json',
        ).json()
        session = UserSession.objects.get(jti=RefreshToken(rotated['refresh'])['jti'])

        client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        # Both access tokens of the session (pre- and post-rotation) are dead.
        for access in (victim['access'], rotated['access']):
            assert client.get(
                '/api/users/auth/me/',
                HTTP_AUTHORIZATION=f'Bearer {access}',
            ).status_code == 401
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
        ).status_code == 401

    def test_refresh_rejects_an_inactive_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(tokens['refresh'])['jti'])
        # Inactive without being blacklisted: the session check alone must refuse.
        UserSession.objects.filter(pk=session.pk).update(is_active=False)

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401


# --- 7a. Refresh-token redemption is single use under concurrency -----------

class TestConcurrentRefreshRedemption:
    """A refresh token is exchanged at most once, even when raced."""

    def _signin(self, client, student):
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        return resp.json()

    def test_claimed_jti_is_refused_before_the_blacklist_row_exists(self, client):
        """Closes the window between the blacklist check and its write.

        Simulates a concurrent winner that has claimed the jti but whose
        ``BlacklistedToken`` row is not committed yet: the second request
        must still be refused exactly like an already blacklisted token.
        """
        student = make_student()
        tokens = self._signin(client, student)
        old = RefreshToken(tokens['refresh'])
        assert session_utils.claim_refresh_jti(old['jti'], old['exp']) is True
        assert not BlacklistedToken.objects.filter(token__jti=old['jti']).exists()

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401
        assert resp.json()['detail'] == 'Token is blacklisted'
        # The loser minted nothing and left the tracked session untouched.
        assert not BlacklistedToken.objects.filter(token__jti=old['jti']).exists()
        assert UserSession.objects.filter(jti=old['jti'], is_active=True).exists()

    def test_claim_helper_admits_a_single_thread(self):
        workers = 8
        barrier = threading.Barrier(workers)
        exp = int(timezone.now().timestamp()) + 300
        results = []
        lock = threading.Lock()

        def claim():
            barrier.wait()
            claimed = session_utils.claim_refresh_jti('raced-jti', exp)
            with lock:
                results.append(claimed)

        threads = [threading.Thread(target=claim) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert results.count(True) == 1

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_redemptions_yield_exactly_one_token_pair(
        self, client, monkeypatch
    ):
        student = make_student()
        tokens = self._signin(client, student)
        old = RefreshToken(tokens['refresh'])
        workers = 6
        barrier = threading.Barrier(workers)
        claim = session_utils.claim_refresh_jti

        def claim_together(jti, exp):
            # Every worker reaches the single-use claim before any of them can
            # rotate; only the cache's atomic add picks a winner. (The barrier
            # also keeps the test's SQLite connections from overlapping.)
            barrier.wait(timeout=10)
            return claim(jti, exp)

        monkeypatch.setattr(user_views, 'claim_refresh_jti', claim_together)

        def redeem(_):
            try:
                return APIClient().post(
                    '/api/users/auth/token/refresh/',
                    {'refresh': tokens['refresh']},
                    content_type='application/json',
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            responses = list(pool.map(redeem, range(workers)))

        statuses = [resp.status_code for resp in responses]
        assert statuses.count(200) == 1
        assert statuses.count(401) == workers - 1
        for resp in responses:
            if resp.status_code == 401:
                assert resp.json()['detail'] == 'Token is blacklisted'
        winner = next(resp.json() for resp in responses if resp.status_code == 200)
        winner_jti = RefreshToken(winner['refresh'])['jti']
        assert BlacklistedToken.objects.filter(token__jti=old['jti']).exists()
        assert UserSession.objects.filter(jti=winner_jti, is_active=True).exists()
        assert not UserSession.objects.filter(jti=old['jti']).exists()


class TestTokenEndpointSessions:
    """Pairs from the primary SPA login path are tracked and revocable."""

    def _login(self, client, student):
        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        return resp.json()

    def test_token_endpoint_pair_is_listed_and_revocable(self, client):
        student = make_student()
        first = self._login(client, student)
        first_jti = RefreshToken(first['refresh'])['jti']
        first_session = UserSession.objects.get(jti=first_jti)
        # Both halves of the pair are bound to the recorded session.
        assert AccessToken(first['access'])['sid'] == str(first_session.id)
        assert RefreshToken(first['refresh'])['sid'] == str(first_session.id)

        # The issued pair is recorded and shows up as the current session.
        listed = client.get(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=first['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )
        assert listed.status_code == 200
        rows = listed.json()
        assert len(rows) == 1
        assert rows[0]['is_current'] is True

        caller = self._login(client, student)
        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=caller['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        assert UserSession.objects.get(jti=first_jti).is_active is False
        assert BlacklistedToken.objects.filter(token__jti=first_jti).exists()
        # The access token is unexpired but its session is dead.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        ).status_code == 401
        refused = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': first['refresh']},
            content_type='application/json',
        )
        assert refused.status_code == 401
        # The caller's own pair keeps working.
        kept = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': caller['refresh']},
            content_type='application/json',
        )
        assert kept.status_code == 200

    def test_token_endpoint_access_token_is_rejected_after_termination(self, client):
        student = make_student()
        victim = self._login(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {victim['access']}",
        ).status_code == 401

    def test_token_endpoint_2fa_challenge_creates_no_session(self, client):
        student = make_student(enable_2fa=True)

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        assert not UserSession.objects.filter(user=student.user).exists()

    def test_bulk_termination_revokes_untracked_refresh_tokens(self, client):
        student = make_student()
        caller = self._login(client, student)
        # A refresh token with no UserSession row must not survive either.
        untracked = RefreshToken.for_user(student.user)

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=caller['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        assert BlacklistedToken.objects.filter(token__jti=untracked['jti']).exists()
        assert not BlacklistedToken.objects.filter(
            token__jti=RefreshToken(caller['refresh'])['jti']
        ).exists()


# --- 7b. WebSocket auth shares the access-token revocation ------------------

@pytest.mark.django_db(transaction=True)
class TestWebsocketTokenRevocation:
    """The WS middleware honours the jti revocation recorded by logout.

    ``transaction=True``: the ORM call runs in the async wrapper's thread with
    its own connection, which cannot see a test wrapped in an open transaction
    (PostgreSQL), so the test data must be committed.
    """

    @staticmethod
    def _resolve_user(token):
        from asgiref.sync import async_to_sync

        from students.authentication import get_user_from_token

        return async_to_sync(get_user_from_token)(token)

    def test_revoked_access_token_is_anonymous(self):
        student = make_student()
        token = AccessToken.for_user(student.user)
        session_utils.revoke_access_token(token)

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False

    def test_live_access_token_resolves_the_user(self):
        student = make_student()
        token = AccessToken.for_user(student.user)

        resolved = self._resolve_user(str(token))

        assert resolved.pk == student.user.pk

    def test_terminated_session_token_is_anonymous(self):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])
        refresh['sid'] = str(session.pk)
        token = refresh.access_token
        session_utils.revoke_session_access(session.pk)

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False

    def test_live_session_token_resolves_the_user(self):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])
        refresh['sid'] = str(session.pk)

        resolved = self._resolve_user(str(refresh.access_token))

        assert resolved.pk == student.user.pk

    def test_sibling_access_token_of_a_revoked_session_is_anonymous(self):
        student = make_student()
        token = AccessToken.for_user(student.user)
        token['sid'] = '424242'
        session_utils.revoke_session_access(token['sid'])

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False


# --- 8. Enumeration timing -------------------------------------------------

class TestEnumerationTiming:
    def test_missing_user_still_runs_the_password_hasher(self, monkeypatch):
        calls = []
        original = CustomUser.set_password

        def spy(self, raw_password, *args, **kwargs):
            calls.append(raw_password)
            return original(self, raw_password, *args, **kwargs)

        monkeypatch.setattr(CustomUser, 'set_password', spy)
        backend = EmailOrUsernameModelBackend()

        assert backend.authenticate(
            request=None, username='ghost@example.com', password='whatever'
        ) is None
        assert calls == ['whatever']


# --- 9. Middleware replaced by a DRF permission ---------------------------

class TestTwoFactorPermission:
    def test_middleware_is_no_longer_installed(self, settings):
        assert 'users.middleware.TwoFactorMiddleware' not in settings.MIDDLEWARE

    def test_unverified_token_is_blocked_with_2fa_required(self, client):
        student = make_student(enable_2fa=True)

        resp = client.get('/api/users/auth/me/', **auth_headers(student.user))

        assert resp.status_code == 403
        assert resp.json()['code'] == '2FA_REQUIRED'

    def test_verified_token_is_allowed(self, client):
        student = make_student(enable_2fa=True)

        resp = client.get('/api/users/auth/me/', **auth_headers(student.user, two_factor=True))

        assert resp.status_code == 200

    def test_non_student_user_without_student_row_gets_no_404(self, client):
        user = CustomUser.objects.create_user(
            email='admin@example.com', username='admin', first_name='Ad',
            password=PASSWORD, user_type='admin',
        )
        assert not Student.objects.filter(user=user).exists()

        resp = client.get('/api/users/auth/me/', **auth_headers(user))

        assert resp.status_code == 200

    def test_2fa_management_endpoints_stay_reachable(self, client):
        student = make_student(enable_2fa=True)

        resp = client.get('/api/users/auth/2fa/status/', **auth_headers(student.user))

        assert resp.status_code == 200


# --- Round 2: backup-code regeneration requires a 2FA proof ----------------

class TestRegenerateBackupCodesProof:
    def _regenerate(self, client, user, two_factor=False, payload=None):
        return client.post(
            '/api/users/auth/2fa/regenerate/',
            payload or {},
            content_type='application/json',
            **auth_headers(user, two_factor),
        )

    def test_unverified_token_without_proof_is_rejected(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        student.user.generate_backup_codes()
        student.user.refresh_from_db()
        stored_before = list(student.user.backup_codes)

        resp = self._regenerate(client, student.user)

        assert resp.status_code == 403
        assert 'codes' not in resp.json()
        student.user.refresh_from_db()
        assert student.user.backup_codes == stored_before

    def test_unverified_token_with_totp_proof_succeeds(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)

        resp = self._regenerate(
            client, student.user, payload={'token': pyotp.TOTP(secret).now()}
        )

        assert resp.status_code == 200
        codes = resp.json()['codes']
        assert len(codes) == 8
        # The freshly returned codes can complete a login challenge.
        challenge = challenge_for(client, student)
        login = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': codes[0]},
            content_type='application/json',
        )
        assert login.status_code == 200

    def test_unverified_token_with_backup_code_proof_succeeds(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        code = student.user.generate_backup_codes()[0]

        resp = self._regenerate(client, student.user, payload={'code': code})

        assert resp.status_code == 200

    def test_unverified_token_with_wrong_proof_is_rejected(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        student.user.generate_backup_codes()
        student.user.refresh_from_db()
        stored_before = list(student.user.backup_codes)

        resp = self._regenerate(
            client, student.user, payload={'token': wrong_totp(secret)}
        )

        assert resp.status_code == 400
        student.user.refresh_from_db()
        assert student.user.backup_codes == stored_before

    def test_verified_token_can_regenerate_without_proof(self, client):
        student = make_student(enable_2fa=True)

        resp = self._regenerate(client, student.user, two_factor=True)

        assert resp.status_code == 200
        assert len(resp.json()['codes']) == 8


# --- Round 2: client IP must not be spoofable via X-Forwarded-For ----------

class TestAccountLockoutKey:
    def test_username_and_email_resolve_to_the_same_bucket(self, rf):
        make_student(email='Mixed@Example.com', username='mixeduser')
        request = rf.get('/')

        assert account_lockout_key(request, 'MIXEDUSER') == account_lockout_key(
            request, 'mixed@example.com'
        )

    def test_collision_bucket_matches_the_account_authenticate_checks(self, rf):
        import uuid

        # The email owner has the higher pk, so email-first resolution and
        # pk-order resolution disagree unless both use the same policy.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='collision@example.com',
            email='first@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='second',
            email='collision@example.com',
        )
        request = rf.get('/')

        # Email is USERNAME_FIELD, so the exact email match wins the collision
        # and the pre-auth lockout bucket follows the same row.
        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='collision@example.com', password='testpass123'
        )
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'collision@example.com') == lockout_key(
            request, f'user:{email_owner.pk}'
        )

    def test_full_authenticate_and_bucket_agree_on_collision(self, rf):
        import uuid

        from django.contrib.auth import authenticate

        # One user's username equals another user's email. The email owner has
        # the higher pk, so pk-order resolution would check the username owner
        # first while a fallback backend could still return the email owner.
        username_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='shared@example.com',
            email='usernameowner@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='emailowner',
            email='shared@example.com',
        )
        username_owner.set_password('username-pass')
        username_owner.save()
        email_owner.set_password('email-pass')
        email_owner.save()
        request = rf.get('/')

        resolved = authenticate(
            request=request, username='shared@example.com', password='email-pass'
        )
        assert resolved is not None
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'shared@example.com') == user_lockout_key(
            request, resolved.pk
        )

    def test_non_string_identifier_is_normalized_instead_of_crashing(self, rf):
        request = rf.get('/')

        assert account_lockout_key(request, 12345) == account_lockout_key(request, '12345')
        assert account_lockout_key(request, ['12345']) == account_lockout_key(
            request, "['12345']"
        )

    def test_exact_match_wins_over_case_variant(self, rf):
        import uuid

        # A case variant of the username has the lower pk; the exact email
        # spelling must still resolve to the email owner.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='bob@example.com',
            email='usernameowner@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='emailowner',
            email='Bob@Example.com',
        )
        request = rf.get('/')

        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='Bob@Example.com', password='testpass123'
        )
        assert resolved is not None
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'Bob@Example.com') == user_lockout_key(
            request, resolved.pk
        )

    def test_case_variant_bucket_matches_the_account_authenticate_checks(self, rf):
        import uuid

        # Identifiers that differ only by case: exact matching would check the
        # username owner while case-insensitive keying punishes the email
        # owner. Both sides must resolve the same row for every casing.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='emailowner',
            email='Bob@Example.com',
        )
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='bob@example.com',
            email='usernameowner@example.com',
        )
        request = rf.get('/')

        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='bob@example.com', password='testpass123'
        )
        assert resolved is not None
        assert account_lockout_key(request, 'bob@example.com') == lockout_key(
            request, f'user:{resolved.pk}'
        )


class TestClientIpTrust:
    def test_default_ignores_forwarded_for(self, rf):
        request = rf.get('/', REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR='1.1.1.1')
        assert client_ip(request) == '10.0.0.1'

    def test_trusted_proxy_uses_rightmost_forwarded_hop(self, rf, settings):
        settings.TRUSTED_PROXY_COUNT = 1
        request = rf.get(
            '/', REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR='6.6.6.6, 1.1.1.1'
        )
        assert client_ip(request) == '1.1.1.1'

    def test_lockout_not_evaded_by_rotating_forwarded_for(self, client):
        student = make_student()
        for i in range(5):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong'},
                content_type='application/json',
                HTTP_X_FORWARDED_FOR=f'9.9.9.{i}',
            )

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
            HTTP_X_FORWARDED_FOR='8.8.8.8',
        )

        assert resp.status_code == 429

    def test_throttle_not_evaded_by_rotating_forwarded_for(self, client):
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                HTTP_X_FORWARDED_FOR=f'7.7.7.{i}',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            HTTP_X_FORWARDED_FOR='7.7.7.99',
        )
        assert resp.status_code == 429


# --- Round 2: TOTP replay guard --------------------------------------------

class TestTotpReplay:
    def test_same_code_cannot_complete_two_challenges(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        code = pyotp.TOTP(secret).now()

        first = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge_for(client, student), 'token': code},
            content_type='application/json',
        )
        second = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge_for(client, student), 'token': code},
            content_type='application/json',
        )

        assert first.status_code == 200
        assert second.status_code == 401

    def test_same_code_cannot_be_verified_twice(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        code = pyotp.TOTP(secret).now()

        first = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': code},
            content_type='application/json',
            **auth_headers(student.user),
        )
        second = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': code},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert first.status_code == 200
        assert second.status_code == 400


# --- Round 2: 2fa claim invalidation on disable / re-enable ----------------

class TestTwoFactorClaimInvalidation:
    def test_disable_revokes_previously_verified_tokens(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        verified_access = access_for(student.user, two_factor=True)
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f'Bearer {verified_access}',
        ).status_code == 200

        resp = client.post(
            '/api/users/auth/2fa/disable/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {verified_access}',
        )

        assert resp.status_code == 200
        student.user.refresh_from_db()
        assert student.user.token_version == 1
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f'Bearer {verified_access}',
        ).status_code == 401

    def test_re_enable_does_not_resurrect_old_verified_token(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        old_verified = access_for(student.user, two_factor=True)
        client.post(
            '/api/users/auth/2fa/disable/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {old_verified}',
        )
        student.user.refresh_from_db()

        new_secret = client.post(
            '/api/users/auth/2fa/enable/', **auth_headers(student.user)
        ).json()['secret']
        re_enabled = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(new_secret).now()},
            content_type='application/json',
            **auth_headers(student.user),
        )
        assert re_enabled.status_code == 200

        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f'Bearer {old_verified}',
        ).status_code == 401


# --- Round 2: refresh honours token_version --------------------------------

class TestRefreshTokenVersion:
    def test_refresh_rejected_after_version_bump(self, client):
        student = make_student()
        tokens = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        ).json()
        student.user.token_version = 1
        student.user.save(update_fields=['token_version'])

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401


# --- Round 2: decrypt does not silently accept corrupt ciphertext ----------

class TestSecretDecryption:
    def test_ciphertext_with_wrong_key_is_not_treated_as_plaintext(self, settings):
        from cryptography.fernet import InvalidToken

        from users.utils.crypto import decrypt_secret, encrypt_secret

        encrypted = encrypt_secret('ABC123')
        settings.SECRET_KEY = 'a-different-secret'

        with pytest.raises(InvalidToken):
            decrypt_secret(encrypted)


# --- Round 3: the 2FA challenge is bound to token_version -------------------

class TestChallengeTokenVersion:
    def test_challenge_is_rejected_after_a_password_reset(self, client):
        student = make_student(enable_2fa=True)
        secret = student.user.get_totp_secret()
        challenge = challenge_for(client, student)

        # Password reset (and logout / session revocation) bumps token_version.
        student.user.token_version += 1
        student.user.save(update_fields=['token_version'])

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_challenge_is_accepted_without_a_version_change(self, client):
        student = make_student(enable_2fa=True)
        secret = student.user.get_totp_secret()
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )

        assert resp.status_code == 200


# --- Round 4: every login path binds its tokens to the recorded session ----

class TestTwoFactorLoginSessions:
    """The 2FA login and enrolment pairs carry the sid of their session."""

    def _assert_bound_and_revocable(self, client, user, tokens):
        user.refresh_from_db()
        session = UserSession.objects.get(jti=RefreshToken(tokens['refresh'])['jti'])
        assert AccessToken(tokens['access'])['sid'] == str(session.id)
        assert RefreshToken(tokens['refresh'])['sid'] == str(session.id)

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(user, two_factor=True),
        )

        assert resp.status_code == 200
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        ).status_code == 401

    def test_challenge_pair_is_session_bound(self, client):
        secret = pyotp.random_base32()
        student = make_student(enable_2fa=True, secret=secret)
        challenge = challenge_for(client, student)

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )

        assert resp.status_code == 200
        self._assert_bound_and_revocable(client, student.user, resp.json())

    def test_verify_enrolment_pair_is_session_bound(self, client):
        student = make_student()
        secret = client.post(
            '/api/users/auth/2fa/enable/', **auth_headers(student.user)
        ).json()['secret']

        resp = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        self._assert_bound_and_revocable(client, student.user, resp.json())


# --- Round 4: profile PATCH never writes back the row loaded at auth -------

def race_next_user_save(monkeypatch, callback):
    """Run ``callback`` just before the next ``CustomUser.save`` commits."""
    real_save = CustomUser.save
    state = {'armed': True}

    def save(self, *args, **kwargs):
        if state['armed']:
            state['armed'] = False
            callback()
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(CustomUser, 'save', save)


class TestProfilePatchTargetedWrite:
    def test_password_change_racing_profile_patch_is_not_reverted(self, client, monkeypatch):
        student = make_student()
        old_access = access_for(student.user)

        def change_password():
            resp = client.post(
                '/api/users/auth/change-password/',
                {
                    'current_password': PASSWORD,
                    'new_password': 'VeryStrongPass2!',
                    'confirm_password': 'VeryStrongPass2!',
                },
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Bearer {old_access}',
            )
            assert resp.status_code == 200

        race_next_user_save(monkeypatch, change_password)

        resp = client.patch(
            '/api/users/auth/me/',
            {'first_name': 'Raced'},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {old_access}',
        )

        assert resp.status_code == 200
        student.user.refresh_from_db()
        assert student.user.first_name == 'Raced'
        assert student.user.check_password('VeryStrongPass2!')
        assert student.user.token_version == 1

    def test_only_editable_columns_are_written(self, client, monkeypatch):
        student = make_student()
        concurrent = {
            'password': make_password('RotatedPass1!'),
            'token_version': 7,
            'two_factor_enabled': True,
            'two_factor_secret': 'rotated-secret',
            'is_active': False,
            'is_staff': True,
            'user_type': 'admin',
            'email_verified': True,
            'email_verification_token': 'rotated-verification',
            'reset_token': 'rotated-reset',
            'reset_token_expiry': timezone.now() + timedelta(hours=1),
        }
        race_next_user_save(
            monkeypatch,
            lambda: CustomUser.objects.filter(pk=student.user.pk).update(**concurrent),
        )

        resp = client.patch(
            '/api/users/auth/me/',
            {'last_name': 'Raced'},
            content_type='application/json',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        student.user.refresh_from_db()
        assert student.user.last_name == 'Raced'
        for field, value in concurrent.items():
            assert getattr(student.user, field) == value, field


# --- Round 4: token/verification endpoints write only their own columns ----

class TestNarrowVerificationAndResetWrites:
    @staticmethod
    def _race_credential_change(monkeypatch, user):
        def change_credentials():
            CustomUser.objects.filter(pk=user.pk).update(
                password=make_password('RotatedPass1!'), token_version=9
            )

        race_next_user_save(monkeypatch, change_credentials)

    @staticmethod
    def _assert_credentials_survived(user):
        user.refresh_from_db()
        assert user.check_password('RotatedPass1!')
        assert user.token_version == 9

    def test_verify_email_keeps_concurrent_credential_change(self, client, monkeypatch):
        user = CustomUserFactory(
            email_verified=False, email_verification_token='verify-token'
        )
        self._race_credential_change(monkeypatch, user)

        resp = client.post(
            '/api/users/auth/verify-email/',
            {'token': 'verify-token'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        self._assert_credentials_survived(user)
        user.refresh_from_db()
        assert user.email_verified is True
        assert user.email_verification_token == ''

    def test_forgot_password_keeps_concurrent_credential_change(self, client, monkeypatch):
        user = CustomUserFactory()
        self._race_credential_change(monkeypatch, user)

        resp = client.post(
            '/api/users/auth/forgot-password/',
            {'email': user.email},
            content_type='application/json',
        )

        assert resp.status_code == 200
        self._assert_credentials_survived(user)
        user.refresh_from_db()
        assert user.reset_token
        assert user.reset_token_expiry is not None

    def test_resend_verification_keeps_concurrent_credential_change(self, client, monkeypatch):
        user = CustomUserFactory(email_verified=False)
        self._race_credential_change(monkeypatch, user)

        resp = client.post(
            '/api/users/auth/resend-verification/',
            **auth_headers(user),
        )

        assert resp.status_code == 200
        self._assert_credentials_survived(user)
        user.refresh_from_db()
        assert user.email_verification_token
