"""Regression tests for the hardened authentication / 2FA flows."""

import pyotp
import pytest
from django.core.cache import caches
from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken

from users.models import CustomUser, Student, UserSession

from .helpers import (
    PASSWORD,
    auth_headers,
    make_student,
    wrong_totp,
)

pytestmark = pytest.mark.django_db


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
