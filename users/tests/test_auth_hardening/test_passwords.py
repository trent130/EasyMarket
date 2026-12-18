"""Regression tests for the hardened authentication / 2FA flows."""
from datetime import timedelta

import pyotp
import pytest
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
)
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from tests.factories import CustomUserFactory
from users.models import UserSession

from .helpers import (
    PASSWORD,
    access_for,
    auth_headers,
    make_student,
)

pytestmark = pytest.mark.django_db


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
