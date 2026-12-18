import logging

from django.db import transaction as db_transaction
from django.utils import timezone

from orders.models import Order

from ..models import PaymentAuditLog, Transaction
from ..mpesa import MpesaClient
from .common import (
    CLOSED_ORDER_STATUSES,
    _amount_matches,
    _bounded_body,
    _bounded_text,
    _callback_amount,
    _callback_receipt,
    _consume_order_stock,
    _normalise_payment_status,
)

logger = logging.getLogger(__name__)


def _mark_payment_completed(
    transaction, order, user, mpesa_receipt=None, reconcile=False
):
    """Persist payment and order completion as one database transaction.

    Returns True when this call completed the payment and False when the
    transaction was already completed (idempotent replay), is no longer
    pending, its order is closed (e.g. canceled), or the order was already
    paid by another attempt.

    ``reconcile`` allows a previously failed attempt to be completed when the
    provider later confirms the money was actually taken.
    """
    completed_at = timezone.now()
    with db_transaction.atomic():
        # Lock the order before its transactions, the same order as the
        # cancel path, so the two cannot deadlock on PostgreSQL.
        locked_order = Order.objects.select_for_update().get(
            id=order.id,
            user=user,
        )
        locked_transaction = Transaction.objects.select_for_update().get(
            id=transaction.id,
            user=user,
        )
        allowed_statuses = {'pending', 'failed'} if reconcile else {'pending'}
        if locked_transaction.status not in allowed_statuses:
            return False
        if locked_order.status in CLOSED_ORDER_STATUSES:
            logger.warning(
                'Refusing to complete payment %s for closed order %s (%s)',
                locked_transaction.transaction_id,
                locked_order.id,
                locked_order.status,
            )
            # The money was really taken: keep the evidence and make the
            # charge refundable even though the order stays closed.
            _record_refund_required(
                locked_transaction,
                locked_order,
                mpesa_receipt,
                f'late payment for {locked_order.status} order',
            )
            return False
        if locked_order.payment_status:
            # A second attempt was paid for an already-paid order. Never
            # complete it silently: keep it as evidence for a refund.
            locked_transaction.status = 'failed'
            locked_transaction.refund_required = True
            duplicate_fields = ['status', 'refund_required', 'updated_at']
            if mpesa_receipt and not locked_transaction.mpesa_receipt:
                locked_transaction.mpesa_receipt = mpesa_receipt
                duplicate_fields.append('mpesa_receipt')
            locked_transaction.save(update_fields=duplicate_fields)
            PaymentAuditLog.objects.create(
                transaction=locked_transaction,
                order=locked_order,
                action='duplicate_payment',
                details={'mpesa_receipt': mpesa_receipt or ''},
            )
            logger.error(
                'Duplicate payment %s for already paid order %s',
                locked_transaction.transaction_id,
                locked_order.id,
            )
            return False

        locked_transaction.status = 'completed'
        update_fields = ['status', 'updated_at']
        # Fill-only: a receipt from an unauthenticated callback body must
        # never replace one that is already stored.
        if mpesa_receipt and not locked_transaction.mpesa_receipt:
            locked_transaction.mpesa_receipt = mpesa_receipt
            update_fields.append('mpesa_receipt')
        locked_transaction.save(update_fields=update_fields)

        order_updates = []
        if not locked_order.payment_status:
            locked_order.payment_status = True
            order_updates.append('payment_status')
        if locked_order.payment_date is None:
            locked_order.payment_date = completed_at
            order_updates.append('payment_date')
        if order_updates:
            order_updates.append('updated_at')
            locked_order.save(update_fields=order_updates)

        # The sale is now real: the reservation is consumed (stock and
        # reserved_stock both drop) so it can never be released later.
        _consume_order_stock(locked_order)
        return True


def _fail_pending_transaction(transaction):
    """Mark a pending transaction failed.

    The order keeps its stock reservation: releasing it here would let another
    order reserve the same units and oversell if this order retries and pays.
    Reservations are released only when the order is canceled/refunded.
    """
    with db_transaction.atomic():
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.status != 'pending':
            return False
        locked.status = 'failed'
        locked.save(update_fields=['status', 'updated_at'])
        return True


def _record_refund_required(transaction, order, mpesa_receipt, reason):
    """Persist a charge that can no longer be applied to its order.

    The provider confirmed that the money was taken, but the order is closed
    or gone. Store the receipt (when known) and flag the transaction so the
    refund endpoint can reverse the charge without marking the order paid.
    """
    with db_transaction.atomic():
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.refund_required:
            # A later callback may know the receipt the first record did not.
            if mpesa_receipt and not locked.mpesa_receipt:
                locked.mpesa_receipt = mpesa_receipt
                locked.save(update_fields=['mpesa_receipt', 'updated_at'])
            return False
        update_fields = ['refund_required', 'updated_at']
        locked.refund_required = True
        if mpesa_receipt and not locked.mpesa_receipt:
            locked.mpesa_receipt = mpesa_receipt
            update_fields.append('mpesa_receipt')
        locked.save(update_fields=update_fields)
        PaymentAuditLog.objects.create(
            transaction=locked,
            order=order,
            action='refund_required',
            details={
                'reason': reason,
                'mpesa_receipt': mpesa_receipt or '',
            },
        )
    logger.error(
        'Payment %s requires a refund (%s)', transaction.transaction_id, reason
    )
    return True


def _record_unverified_success(transaction, callback_data):
    """Keep a success callback Daraja could not confirm yet.

    The callback body is unauthenticated, so its receipt is kept only as
    bounded audit evidence: it is never written to
    ``Transaction.mpesa_receipt``, which the refund path treats as the
    provider-issued receipt. An audit row marks the attempt so a later
    provider query - verify_payment or expire_stale_payments - can complete
    or close it and store Daraja's own receipt. It never completes the order
    on its own.
    """
    receipt = _callback_receipt(callback_data)
    PaymentAuditLog.objects.create(
        transaction=transaction,
        order=transaction.order,
        action='unverified_success',
        details={
            'mpesa_receipt': receipt or '',
            'callback_amount': _bounded_text(_callback_amount(callback_data), 50),
            'raw_body': _bounded_body(callback_data),
        },
    )


def _query_provider_status(transaction):
    """Ask Daraja for the real status; None when it cannot be determined."""
    try:
        return _normalise_payment_status(
            MpesaClient().check_payment_status(transaction.checkout_request_id)
        )
    except Exception:
        logger.exception(
            'Could not confirm M-Pesa status for transaction %s',
            transaction.transaction_id,
        )
        return None


def _query_provider_payment(transaction):
    """Ask Daraja for the status and, when it sends one, its receipt.

    Returns None when the provider cannot be reached or answers something
    malformed.
    """
    try:
        details = MpesaClient().query_payment_status(
            transaction.checkout_request_id
        )
    except Exception:
        logger.exception(
            'Could not confirm M-Pesa status for transaction %s',
            transaction.transaction_id,
        )
        return None
    if not isinstance(details, dict):
        return None
    return {
        'status': _normalise_payment_status(details.get('status')),
        'receipt': details.get('receipt'),
    }


def _store_verified_receipt(transaction, callback_data):
    """Store a receipt from a replayed success callback after verification.

    A receipt is never trusted from the body alone: the amount must match,
    Daraja must confirm the payment succeeded, and when Daraja returns its own
    receipt the two must agree. An existing receipt is never overwritten from
    an unauthenticated body; a conflicting one is audited for reconciliation.
    """
    receipt = _callback_receipt(callback_data)
    if not receipt or transaction.mpesa_receipt == receipt:
        # Nothing to store: a replay must not call the provider again.
        return False
    if not _amount_matches(transaction.amount, _callback_amount(callback_data)):
        return False
    provider = _query_provider_payment(transaction)
    if provider is None or provider['status'] != 'completed':
        return False
    provider_receipt = provider.get('receipt')
    with db_transaction.atomic():
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        previous = locked.mpesa_receipt
        if previous == receipt:
            # Another request stored it while this one was verifying.
            return False
        conflict = None
        if provider_receipt and provider_receipt != receipt:
            # Daraja's own record disagrees with the callback body.
            conflict = 'provider_receipt_mismatch'
        elif previous:
            # Never replace a stored receipt from an unauthenticated body.
            conflict = 'existing_receipt'
        if conflict:
            PaymentAuditLog.objects.create(
                transaction=locked,
                order=locked.order,
                action='receipt_mismatch',
                details={
                    'reason': conflict,
                    'previous_receipt': previous,
                    'mpesa_receipt': receipt,
                    'provider_receipt': provider_receipt or '',
                    'raw_body': _bounded_body(callback_data),
                },
            )
            return False
        locked.mpesa_receipt = receipt
        locked.save(update_fields=['mpesa_receipt', 'updated_at'])
        PaymentAuditLog.objects.create(
            transaction=locked,
            order=locked.order,
            action='receipt_stored',
            details={
                'mpesa_receipt': receipt,
                'provider_receipt': provider_receipt or '',
                'raw_body': _bounded_body(callback_data),
            },
        )
    transaction.mpesa_receipt = receipt
    return True
