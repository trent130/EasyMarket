"""2FA secret encryption: dedicated key, rotation and corrupt data.

The stored TOTP secret must stay decryptable through a key rotation, and a
secret that no configured key can decrypt must never 500 an auth request.
"""
from io import StringIO

import pyotp
import pytest
from cryptography.fernet import InvalidToken
from django.core.management import call_command

from users.models import CustomUser, Student
from users.utils import two_factor as tf_utils
from users.utils.crypto import decrypt_secret, encrypt_secret

pytestmark = pytest.mark.django_db

PASSWORD = 'StrongPass1!'


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


def make_student(enable_2fa=True, secret=None):
    user = CustomUser.objects.create_user(
        email='rotation@example.com',
        username='rotation',
        password=PASSWORD,
        user_type='student',
    )
    student = Student.objects.get(user=user)
    if enable_2fa:
        secret = secret or pyotp.random_base32()
        student.set_totp_secret(secret)
        student.two_factor_enabled = True
        student.save()
    return student, secret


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


class TestKeyRotation:
    def test_secret_encrypted_with_old_key_still_decrypts(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        ciphertext = encrypt_secret('ABC123')

        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key', 'old-key']

        assert decrypt_secret(ciphertext) == 'ABC123'

    def test_new_key_is_used_for_encryption(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key', 'old-key']
        ciphertext = encrypt_secret('ABC123')

        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key']
        assert decrypt_secret(ciphertext) == 'ABC123'

        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        with pytest.raises(InvalidToken):
            decrypt_secret(ciphertext)

    def test_secret_key_derived_fallback_still_decrypts(self, settings):
        # Legacy data (migration 0007) was encrypted with SECRET_KEY alone.
        settings.TWO_FACTOR_ENCRYPTION_KEYS = []
        ciphertext = encrypt_secret('ABC123')

        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key']

        assert decrypt_secret(ciphertext) == 'ABC123'

    def test_corrupt_ciphertext_raises_instead_of_returning_garbage(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key']

        with pytest.raises(InvalidToken):
            decrypt_secret('gAAAAAB-corrupt-token')

    def test_legacy_plaintext_is_returned_unchanged(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key']

        assert decrypt_secret('JBSWY3DPEHPK3PXP') == 'JBSWY3DPEHPK3PXP'


class TestUndecryptableSecret:
    def test_consume_totp_returns_false_instead_of_raising(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        student, secret = make_student()
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['some-other-key']

        assert tf_utils.consume_totp(student, pyotp.TOTP(secret).now()) is False

    def test_challenge_accepts_backup_code_instead_of_500(self, client, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        student, secret = make_student()
        backup_codes = student.generate_backup_codes()
        challenge = challenge_for(client, student)

        # The TOTP secret can no longer be decrypted: the TOTP attempt is a
        # clean 401, not a server error.
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['some-other-key']
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 401

        # A backup code still completes the challenge.
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': backup_codes[0]},
            content_type='application/json',
        )
        assert resp.status_code == 200


class TestReencryptCommand:
    def test_reencrypts_secrets_for_rotation(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        student, secret = make_student()

        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key', 'old-key']
        out = StringIO()
        call_command('reencrypt_2fa_secrets', stdout=out)

        student.refresh_from_db()
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['new-key']
        assert student.get_totp_secret() == secret
        assert 'Re-encrypted 1 secret(s), skipped 0.' in out.getvalue()

    def test_skips_secrets_no_key_can_decrypt(self, settings):
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['old-key']
        student, _ = make_student()
        settings.TWO_FACTOR_ENCRYPTION_KEYS = ['some-other-key']

        err = StringIO()
        call_command('reencrypt_2fa_secrets', stderr=err)

        student.refresh_from_db()
        with pytest.raises(InvalidToken):
            student.get_totp_secret()
        assert 'Skipping student' in err.getvalue()
