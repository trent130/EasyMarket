"""Symmetric encryption helpers for secrets stored at rest.

The Fernet key is derived from ``settings.SECRET_KEY`` so no extra
configuration is required. Rotating SECRET_KEY invalidates stored
ciphertexts, which is expected.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet():
    digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value):
    """Encrypt a plaintext secret. Empty values are returned unchanged."""
    if not value:
        return value
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(value):
    """Decrypt a stored secret.

    Values written before encryption was introduced are plaintext; they are
    returned unchanged (migration 0007 re-encrypts existing rows). A value
    that looks like Fernet ciphertext but cannot be decrypted is an error
    (e.g. SECRET_KEY changed) and is not silently treated as plaintext.
    """
    if not value:
        return value
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        # Fernet tokens start with version byte 0x80 -> base64 "gAAAA".
        if value.startswith('gAAAA'):
            raise
        return value
