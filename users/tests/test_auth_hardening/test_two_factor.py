"""Regression tests for the hardened authentication / 2FA flows."""

import pyotp
import pytest
from django.core import signing
from django.core.cache import caches
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from users.models import CustomUser, Student, UserSession
from users.utils import two_factor as tf_utils

from .helpers import (
    PASSWORD,
    access_for,
    auth_headers,
    challenge_for,
    make_student,
    wrong_totp,
)

pytestmark = pytest.mark.django_db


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
