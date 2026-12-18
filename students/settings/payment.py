import os

from django.core.exceptions import ImproperlyConfigured

from .base import DEBUG
from .env import _env_int

PAYMENT_MODEL = 'students.Payment'
PAYMENT_VARIANTS = {
    'default': ('payments.dummy.DummyProvider', {
        'url': '/payment/process/',
    }),
}


# Public origin the app is reachable at. Payment providers call back to it,
# so in production it must be set and must be HTTPS.
PAYMENT_HOST = os.getenv(
    'PAYMENT_HOST', 'http://localhost:8000' if DEBUG else ''
).strip()
if not DEBUG:
    if not PAYMENT_HOST:
        raise ImproperlyConfigured('PAYMENT_HOST must be set when DEBUG=False')
    if not PAYMENT_HOST.startswith('https://'):
        raise ImproperlyConfigured('PAYMENT_HOST must use HTTPS when DEBUG=False')


MPESA_CALLBACK_URL = os.getenv('MPESA_CALLBACK_URL', 'mpesa_callback')
# Empty used to fall through to production endpoints in payment/config.py.
# Require sandbox|production explicitly: unset defaults to sandbox in dev,
# and production must state which environment it talks to.
MPESA_ENVIRONMENT = os.getenv(
    'MPESA_ENVIRONMENT', 'sandbox' if DEBUG else ''
).strip().lower()
if MPESA_ENVIRONMENT not in {'sandbox', 'production'}:
    raise ImproperlyConfigured(
        "MPESA_ENVIRONMENT must be explicitly 'sandbox' or 'production'"
    )
MPESA_CONSUMER_KEY = os.getenv('MPESA_CONSUMER_KEY')
MPESA_CONSUMER_SECRET = os.getenv('MPESA_CONSUMER_SECRET')
MPESA_SHORTCODE = os.getenv('MPESA_SHORTCODE', '174379')
MPESA_EXPRESS_SHORTCODE = os.getenv('MPESA_EXPRESS_SHORTCODE', '174379')
MPESA_SHORTCODE_TYPE = os.getenv('MPESA_SHORTCODE_TYPE', 'paybill')
MPESA_PASSKEY = os.getenv('MPESA_PASSKEY')
MPESA_INITIATOR_USERNAME = os.getenv('MPESA_INITIATOR_USERNAME')
MPESA_INITIATOR_SECURITY_CREDENTIALS = os.getenv('MPESA_INITIATOR_SECURITY_CREDENTIALS')
if not DEBUG:
    # Credential material only: shortcodes, the initiator username and the
    # callback allowlist have safe defaults / are not secrets.
    _missing_mpesa = [
        name
        for name in (
            'MPESA_CONSUMER_KEY',
            'MPESA_CONSUMER_SECRET',
            'MPESA_PASSKEY',
            'MPESA_INITIATOR_SECURITY_CREDENTIALS',
        )
        if not os.getenv(name, '').strip()
    ]
    if _missing_mpesa:
        raise ImproperlyConfigured(
            'M-Pesa is not configured: '
            + ', '.join(_missing_mpesa)
            + ' must be set when DEBUG=False'
        )
# Optional comma-separated allowlist of source IPs for M-Pesa callbacks.
# When empty the allowlist check is disabled (e.g. local development).
MPESA_CALLBACK_IP_ALLOWLIST = [
    ip.strip()
    for ip in os.getenv('MPESA_CALLBACK_IP_ALLOWLIST', '').split(',')
    if ip.strip()
]

# A pending payment attempt older than this is stale: `expire_stale_payments`
# resolves it with the provider and cancels unpaid orders, releasing stock.
PAYMENT_ATTEMPT_TTL_SECONDS = _env_int(
    'PAYMENT_ATTEMPT_TTL_SECONDS', 24 * 60 * 60, minimum=1
)
