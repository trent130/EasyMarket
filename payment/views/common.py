import json
import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings

from orders.models import Order

logger = logging.getLogger(__name__)


PAYMENT_TIMEOUT_SECONDS = 120
CLOSED_ORDER_STATUSES = ('canceled', 'refunded', 'returned')


def _normalise_payment_status(value):
    """Map provider and model status values to the public API contract."""
    normalised = str(value or '').strip().lower()
    if normalised in {'completed', 'success', 'succeeded'}:
        return 'completed'
    if normalised in {'failed', 'timeout', 'timed_out', 'cancelled', 'canceled'}:
        return 'failed'
    # Unknown provider codes mean "not decided yet", never "failed": the
    # money may still have moved.
    return 'pending'


def _order_for_transaction(transaction):
    """Resolve the order linked to a transaction.

    New transactions carry an explicit FK. Older rows only have the
    ``Order-<id>`` reference, so that legacy format is still parsed as a
    fallback instead of being trusted as the primary link.
    """
    if transaction.order_id:
        return Order.objects.filter(
            id=transaction.order_id,
            user=transaction.user,
        ).first()
    prefix = 'Order-'
    if not transaction.reference.startswith(prefix):
        return None
    try:
        order_id = int(transaction.reference[len(prefix):])
    except (TypeError, ValueError):
        return None
    return Order.objects.filter(
        id=order_id,
        user=transaction.user,
        total_amount=transaction.amount,
    ).first()


def _callback_amount(callback_data):
    """Extract the paid Amount from an STK callback body, if present."""
    metadata = callback_data.get('CallbackMetadata')
    if not isinstance(metadata, dict):
        return None
    items = metadata.get('Item')
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get('Name') == 'Amount':
            return item.get('Value')
    return None


def _amount_matches(expected, value):
    try:
        return Decimal(str(value)) == expected
    except (InvalidOperation, TypeError, ValueError):
        return False


AUDIT_BODY_LIMIT = 2000


def _bounded_text(value, limit=255):
    """Cap one caller-controlled value before it is stored in an audit row."""
    text = '' if value is None else str(value)
    return text[:limit]


def _bounded_body(data, limit=AUDIT_BODY_LIMIT):
    """Trim an untrusted callback body before storing it in an audit row.

    Callback endpoints are unauthenticated, so the client controls the
    payload: the audit trail must not be usable as a storage amplifier.
    """
    if not isinstance(data, dict):
        return {}
    try:
        text = json.dumps(data, default=str)
    except (TypeError, ValueError):
        return {'unrepresentable': True}
    if len(text) <= limit:
        return data
    return {'truncated': text[:limit]}


def _callback_ip_allowed(request):
    """Check the source IP against the optional env-configured allowlist.

    Only REMOTE_ADDR is trusted. X-Forwarded-For is deliberately ignored
    because it is client-controlled; deployments behind a proxy must
    allowlist the proxy address (or extend this check deliberately).
    """
    allowlist = getattr(settings, 'MPESA_CALLBACK_IP_ALLOWLIST', None) or []
    if not allowlist:
        return True
    return request.META.get('REMOTE_ADDR') in allowlist


def _release_order_stock(order):
    try:
        order.release_reserved_stock()
    except Exception:  # never let stock cleanup break payment bookkeeping
        logger.exception('Could not release reserved stock for order %s', order.pk)


def _consume_order_stock(order):
    """Turn a paid order's reservation into a sale.

    Never raises: a stock problem must not roll back the payment record.
    """
    try:
        order.consume_reserved_stock()
    except Exception:
        logger.exception('Could not consume reserved stock for order %s', order.pk)


def _callback_receipt(callback_data):
    """Extract the M-Pesa receipt number from an STK callback body."""
    metadata = callback_data.get('CallbackMetadata') or {}
    items = metadata.get('Item')
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get('Name') == 'MpesaReceiptNumber':
            value = item.get('Value')
            # Same bound as Transaction.mpesa_receipt: the body is attacker
            # controlled and is copied into audit rows.
            return str(value)[:50] if value else None
    return None
