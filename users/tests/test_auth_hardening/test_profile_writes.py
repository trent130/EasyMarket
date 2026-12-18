"""Regression tests for the hardened authentication / 2FA flows."""
from datetime import timedelta

import pytest
from django.contrib.auth.hashers import make_password
from django.utils import timezone

from tests.factories import CustomUserFactory
from users.models import CustomUser

from .helpers import (
    PASSWORD,
    access_for,
    auth_headers,
    make_student,
    race_next_user_save,
)

pytestmark = pytest.mark.django_db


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
