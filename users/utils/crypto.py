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
    returned unchanged so existing accounts keep working until the next write.
    """
    if not value:
        return value
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        return value
