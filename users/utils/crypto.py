"""Symmetric encryption helpers for secrets stored at rest.

Two-factor secrets are encrypted with Fernet. Key material comes from
``settings.TWO_FACTOR_ENCRYPTION_KEYS`` (env ``TWO_FACTOR_ENCRYPTION_KEY``,
comma-separated): the first key encrypts new values and every key is tried
when decrypting, so a key can be rotated without locking users out. The
``SECRET_KEY``-derived key is always accepted as the last fallback because
data written before the dedicated key existed (including migration 0007)
was encrypted with it.

See docs/operations.md for the rotation procedure.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet_for(secret):
    digest = hashlib.sha256(secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _key_material():
    """Key strings to try, primary (encryption) key first."""
    configured = [
        key for key in getattr(settings, 'TWO_FACTOR_ENCRYPTION_KEYS', []) if key
    ]
    return configured + [settings.SECRET_KEY]


def _fernets():
    return [_fernet_for(secret) for secret in _key_material()]


def encrypt_secret(value):
    """Encrypt a plaintext secret with the primary key. Empty values are returned unchanged."""
    if not value:
        return value
    return _fernets()[0].encrypt(value.encode()).decode()


def decrypt_secret(value):
    """Decrypt a stored secret, trying every configured key.

    Values written before encryption was introduced are plaintext; they are
    returned unchanged (migration 0007 re-encrypts existing rows). A value
    that looks like Fernet ciphertext but cannot be decrypted with any key
    (e.g. the key was rotated out) raises ``InvalidToken`` and is never
    silently treated as plaintext.
    """
    if not value:
        return value
    for fernet in _fernets():
        try:
            return fernet.decrypt(value.encode()).decode()
        except (InvalidToken, ValueError):
            continue
    # Fernet tokens start with version byte 0x80 -> base64 "gAAAA".
    if value.startswith('gAAAA'):
        raise InvalidToken('Could not decrypt secret with any configured key')
    return value
