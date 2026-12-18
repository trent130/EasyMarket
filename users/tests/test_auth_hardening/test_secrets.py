"""Regression tests for the hardened authentication / 2FA flows."""

import pyotp
import pytest
from django.contrib.auth.hashers import identify_hasher

from .helpers import (
    PASSWORD,
    make_student,
)

pytestmark = pytest.mark.django_db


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


class TestSecretDecryption:
    def test_ciphertext_with_wrong_key_is_not_treated_as_plaintext(self, settings):
        from cryptography.fernet import InvalidToken

        from users.utils.crypto import decrypt_secret, encrypt_secret

        encrypted = encrypt_secret('ABC123')
        settings.SECRET_KEY = 'a-different-secret'

        with pytest.raises(InvalidToken):
            decrypt_secret(encrypted)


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
