import base64
import io
import logging
import secrets
import string

import pyotp
import qrcode
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.core import signing

from ..models import CustomUser
from .security_cache import security_cache, security_cache_operation

logger = logging.getLogger(__name__)

ISSUER_NAME = getattr(settings, 'TWO_FACTOR_ISSUER_NAME', 'EasyMarket')
CHALLENGE_SALT = 'users.two_factor.challenge'
CHALLENGE_MAX_AGE = 5 * 60  # seconds
CHALLENGE_CACHE_PREFIX = '2fa-challenge:'


def generate_totp_secret():
    """Generate a new TOTP secret key"""
    return pyotp.random_base32()


def generate_totp(secret):
    """Create a TOTP object for a given secret"""
    return pyotp.TOTP(secret)


def verify_totp(secret, token, valid_window=1):
    """Verify a TOTP token against a secret."""
    if not secret or not token:
        return False
    try:
        return pyotp.TOTP(secret).verify(str(token), valid_window=valid_window)
    except Exception:
        return False


def generate_qr_code(secret, email):
    """Generate a QR code for the TOTP secret"""
    totp = pyotp.TOTP(secret)
    provisioning_uri = totp.provisioning_uri(
        email,
        issuer_name=ISSUER_NAME,
    )

    # Generate QR code
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(provisioning_uri)
    qr.make(fit=True)

    # Create QR code image
    img = qr.make_image(fill_color="black", back_color="white")
    # Convert to base64
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')
    return f"data:image/png;base64,{base64.b64encode(buffer.getvalue()).decode()}"


def generate_backup_codes(count=8):
    """Generate plaintext backup codes (hash them before storage)."""
    alphabet = string.ascii_uppercase + string.digits
    return [
        ''.join(secrets.choice(alphabet) for _ in range(8))
        for _ in range(count)
    ]


def get_student(user):
    """Return the user's Student row, or None for non-student accounts."""
    return getattr(user, 'student_profile', None)


def requires_2fa(user):
    """Whether this account has 2FA enabled and therefore must complete a challenge."""
    student = get_student(user)
    return bool(student and student.two_factor_enabled)


def verify_student_totp(student, token):
    """Verify a TOTP token against the server-stored secret only."""
    return verify_totp(student.get_totp_secret(), token)


TOTP_REPLAY_PREFIX = '2fa-used-otp:'


def consume_totp(student, token):
    """Verify a TOTP token and atomically mark it used (replay guard).

    A code stays valid for its time step (plus the accepted window), so the
    same code must not be accepted twice for the same account.

    When the stored secret cannot be decrypted (every configured encryption
    key was rotated out) this returns False instead of raising, so callers can
    still accept a backup code.
    """
    try:
        verified = verify_student_totp(student, token)
    except InvalidToken:
        logger.warning(
            'TOTP secret for user %s cannot be decrypted; falling back to backup codes',
            student.user_id,
        )
        return False
    if not verified:
        return False
    key = f'{TOTP_REPLAY_PREFIX}{student.user_id}:{token}'
    # cache.add is a single atomic operation (locmem lock / Redis SETNX).
    # A cache outage fails closed: without the replay guard the code could be
    # accepted twice.
    with security_cache_operation():
        return bool(security_cache().add(key, True, timeout=120))


def is_path_protected(path):
    """Check if a path requires 2FA verification"""
    protected_paths = getattr(settings, 'TWO_FACTOR_SETTINGS', {}).get('PROTECTED_PATHS', [])
    return any(path.startswith(protected) for protected in protected_paths)


# --- Short-lived, single-use login challenge tokens -------------------------
#
# NOTE: single-use state lives in Django's cache. LocMemCache is per process;
# configure a shared cache (Redis) when running multiple workers.

def create_challenge_token(user):
    """Create a signed, short-lived, single-use token bound to ``user``.

    The payload records the user's ``token_version`` so a challenge issued
    before a password reset (or any session revocation) cannot be redeemed
    after it.
    """
    jti = secrets.token_urlsafe(16)
    token = signing.dumps(
        {'uid': str(user.pk), 'jti': jti, 'ver': user.token_version},
        salt=CHALLENGE_SALT,
    )
    with security_cache_operation():
        security_cache().set(f'{CHALLENGE_CACHE_PREFIX}{jti}', str(user.pk), CHALLENGE_MAX_AGE)
    return token


def get_challenge_user(token):
    """Resolve a challenge token to ``(user, jti)`` without consuming it.

    Returns ``(None, None)`` when the token is invalid, expired, already
    consumed, or bound to a different user. Raises
    ``AuthBackendUnavailable`` (HTTP 503) when the cache is down: without it
    a token could not be checked for single use.
    """
    try:
        payload = signing.loads(token, salt=CHALLENGE_SALT, max_age=CHALLENGE_MAX_AGE)
    except signing.BadSignature:
        return None, None

    jti = payload.get('jti')
    uid = payload.get('uid')
    if not jti or not uid:
        return None, None
    with security_cache_operation():
        stored_uid = security_cache().get(f'{CHALLENGE_CACHE_PREFIX}{jti}')
    if not stored_uid or stored_uid != uid:
        return None, None
    user = CustomUser.objects.filter(pk=uid, is_active=True).first()
    if user is None:
        return None, None
    # A token minted before a password reset / logout carries an older
    # token_version and must not be redeemable any more.
    if payload.get('ver', 0) != (user.token_version or 0):
        return None, None
    return user, jti


def consume_challenge_token(jti):
    """Atomically claim a challenge token.

    Returns False when it was already consumed by a concurrent request, so a
    challenge can never be redeemed twice even under a race. Raises
    ``AuthBackendUnavailable`` (HTTP 503) when the cache is down.
    """
    if not jti:
        return False
    key = f'{CHALLENGE_CACHE_PREFIX}{jti}'
    with security_cache_operation():
        if security_cache().get(f'{key}:used'):
            return False
        claimed = bool(security_cache().add(f'{key}:used', True, CHALLENGE_MAX_AGE))
        if claimed:
            security_cache().delete(key)
    return claimed
