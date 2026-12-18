import logging

from django.db import transaction as db_transaction

from orders.models import Order

from ..models import PaymentAuditLog, Transaction
from ..mpesa import MpesaClient
from .common import _order_for_transaction, _release_order_stock

logger = logging.getLogger(__name__)


def _finalise_refund(
    locked, locked_order, reversed_amount, source, details=None
):
    """Apply a confirmed reversal amount to a locked refund claim.

    The caller holds the transaction row lock and has checked that the claim
    is still ``refund_pending``. Returns True when the whole payment is now
    refunded.
    """
    locked.refunded_amount = locked.refunded_amount + reversed_amount
    is_full_refund = locked.refunded_amount >= locked.amount
    audit_details = {
        'source': source,
        'amount': str(reversed_amount),
        'refunded_total': str(locked.refunded_amount),
        **(details or {}),
    }
    if is_full_refund:
        locked.status = 'refunded'
        locked.save(update_fields=['status', 'refunded_amount', 'updated_at'])
        # A refund_required charge never paid its order (duplicate or late
        # payment after cancel/delete): reversing it must not change the
        # order's state.
        if locked_order is not None and not locked.refund_required:
            locked_order.status = 'refunded'
            locked_order.payment_status = False
            locked_order.save(update_fields=[
                'status', 'payment_status', 'updated_at',
            ])
            _release_order_stock(locked_order)
        PaymentAuditLog.objects.create(
            transaction=locked,
            order=locked_order,
            action='refund_confirmed',
            details=audit_details,
        )
    else:
        # Partial refund: the payment is still (partly) valid.
        audit_details['transaction_amount'] = str(locked.amount)
        locked.status = 'failed' if locked.refund_required else 'completed'
        locked.save(update_fields=['status', 'refunded_amount', 'updated_at'])
        PaymentAuditLog.objects.create(
            transaction=locked,
            order=locked_order,
            action='partial_refund_confirmed',
            details=audit_details,
        )
    return is_full_refund


def _reopen_refund(
    locked,
    locked_order,
    source,
    action='refund_reopened',
    reason='',
    details=None,
):
    """Release a refund claim whose reversal definitively did not happen.

    The caller holds the row lock and has checked ``refund_pending``. The
    claim metadata (amount, conversation id) is kept for the audit trail; a
    retry overwrites it.
    """
    locked.status = 'failed' if locked.refund_required else 'completed'
    locked.save(update_fields=['status', 'updated_at'])
    PaymentAuditLog.objects.create(
        transaction=locked,
        order=locked_order,
        action=action,
        details={'source': source, 'reason': reason, **(details or {})},
    )


def _settlement_ids(locked, conversation_id='', originator_id=''):
    """Ids recorded with a settlement.

    A callback may carry only one of the two id fields, but the claim knows
    both: recording the stored ones too means a replay carrying the other id
    is still recognised as the same reversal.
    """
    return {
        'conversation_id': (
            conversation_id or locked.reversal_conversation_id
        ),
        'originator_conversation_id': (
            originator_id or locked.reversal_originator_conversation_id
        ),
    }


def _reversal_callback_matches(transaction, callback_ids):
    """True when an unauthenticated callback names the in-flight reversal.

    The M-Pesa receipt is known to the payer (it is on their SMS), so it may
    only locate a candidate claim, never prove a reversal. The conversation
    ids are issued by Daraja for this reversal: at least one of them must be
    echoed by the callback before anything is applied.
    """
    callback_ids = {str(value) for value in callback_ids if value}
    claim_ids = {
        transaction.reversal_conversation_id,
        transaction.reversal_originator_conversation_id,
    } - {'', None}
    return bool(callback_ids and claim_ids and callback_ids & claim_ids)


def _reversal_already_settled(transaction, callback_ids):
    """True when a reversal callback belongs to an earlier settled reversal.

    The M-Pesa receipt is shared by every reversal of the same payment, so it
    alone cannot tell a delayed callback from one for the current claim.
    Callbacks may carry the ConversationID or the OriginatorConversationID,
    so both are compared against every settled reversal. Settlements recorded
    before the current claim started (its refund_requested audit) are the
    only ones that count: the claim's own timeout is not a settlement.
    """
    callback_ids = {
        str(value) for value in callback_ids if value
    }
    claim_ids = {
        transaction.reversal_conversation_id,
        transaction.reversal_originator_conversation_id,
    } - {''}
    if callback_ids & claim_ids:
        # It names the reversal this claim is waiting for.
        return False
    # Every action that settles or releases a reversal, whichever path wrote
    # it: callbacks and the reconcile_refunds command.
    settled = PaymentAuditLog.objects.filter(
        transaction=transaction,
        action__in=(
            'refund_confirmed',
            'partial_refund_confirmed',
            'refund_failed',
            'refund_timeout',
            'refund_reopened',
        ),
    )
    claim_start = (
        PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_requested'
        )
        .order_by('-created_at')
        .values_list('created_at', flat=True)
        .first()
    )
    if claim_start is not None:
        # A callback for a reversal settled before this claim began is stale.
        settled = settled.filter(created_at__lt=claim_start)
    if not callback_ids:
        # Neither id: a receipt-only replay cannot be attributed, so keep it
        # away from any claim that follows a settled reversal.
        return settled.exists()
    for details in settled.values_list('details', flat=True):
        if not isinstance(details, dict):
            continue
        recorded = {
            str(details.get('conversation_id') or ''),
            str(details.get('originator_conversation_id') or ''),
        }
        if callback_ids & recorded:
            return True
    return False


def _query_reversal_status(transaction):
    """Ask Daraja about an in-flight reversal.

    Returns ``(status, provider_result)`` where status is ``reversed``,
    ``rejected`` or ``unknown``. The status API answers asynchronously, so an
    accepted query normally yields ``unknown``: the claim must then be kept
    (a second reversal would refund the same money twice) and audited.
    """
    try:
        result = MpesaClient().query_transaction_status(
            transaction_id=transaction.mpesa_receipt,
            conversation_id=transaction.reversal_conversation_id,
        )
    except Exception:
        logger.exception(
            'Could not query the reversal status for transaction %s',
            transaction.transaction_id,
        )
        return 'unknown', None
    if not isinstance(result, dict):
        return 'unknown', None
    return result.get('status') or 'unknown', result


def _reconcile_refund(transaction, outcome, source, reason='', details=None):
    """Finalise (``reversed``) or reopen (``rejected``) a refund claim.

    Returns True when the claim changed. Any other outcome is ignored so a
    caller can never release a claim on ambiguous evidence by accident.
    """
    if outcome not in {'reversed', 'rejected'}:
        return False
    order = transaction.order or _order_for_transaction(transaction)
    order_id = order.pk if order is not None else None
    settlement_details = dict(details or {})
    with db_transaction.atomic():
        # Lock Order then Transaction, the same order as every other path.
        locked_order = (
            Order.objects.select_for_update().filter(pk=order_id).first()
            if order_id is not None
            else None
        )
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.status != 'refund_pending':
            return False
        # Record both ids of the reversal this settlement belongs to: the
        # receipt is shared by every reversal of a payment, so a later
        # delayed callback can only be attributed to the old reversal
        # through its ids (Daraja may send either one).
        for key, value in _settlement_ids(locked).items():
            if not settlement_details.get(key):
                settlement_details[key] = value
        if outcome == 'reversed':
            reversed_amount = locked.refund_amount
            if reversed_amount is None:
                reversed_amount = locked.amount - locked.refunded_amount
            _finalise_refund(
                locked,
                locked_order,
                reversed_amount,
                source,
                settlement_details,
            )
        else:
            _reopen_refund(
                locked,
                locked_order,
                source,
                reason=reason,
                details=settlement_details,
            )
    return True
