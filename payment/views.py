import json
import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction as db_transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import (
    action,
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from orders.models import Order, Refund
from users.permissions import IsAppAdmin, TwoFactorVerified

from .models import PaymentAuditLog, Transaction
from .mpesa import MpesaClient, reversal_status_from_result
from .serializers import (
    MpesaPaymentSerializer,
    PaymentHistorySerializer,
    PaymentReceiptSerializer,
    PaymentVerificationSerializer,
    RefundSerializer,
    # CardPaymentSerializer,
    TransactionSerializer,
)

logger = logging.getLogger(__name__)

PAYMENT_TIMEOUT_SECONDS = 120
CLOSED_ORDER_STATUSES = ('canceled', 'refunded', 'returned')


class MpesaWebhookThrottle(SimpleRateThrottle):
    """IP-keyed throttle base for the anonymous M-Pesa webhooks.

    SimpleRateThrottle (not AnonRateThrottle) so a caller presenting a valid
    token cannot bypass the limit on this unauthenticated callback.
    """

    def get_cache_key(self, request, view):
        return self.cache_format % {
            'scope': self.scope,
            'ident': self.get_ident(request),
        }


class MpesaStatusResultThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_status_result'


class MpesaCallbackThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_callback'


class MpesaValidationThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_validation'


class MpesaReversalCallbackThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_reversal_callback'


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


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, TwoFactorVerified]
    serializer_class = TransactionSerializer
    lookup_field = 'transaction_id'

    def get_queryset(self):
        return Transaction.objects.filter(user=self.request.user)

    @action(detail=False, methods=['post'])
    def mpesa(self, request):
        serializer = MpesaPaymentSerializer(
            data=request.data,
            context={'request': request},
        )
        if not serializer.is_valid():
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )
        phone_number = serializer.validated_data['phone_number']
        order_id = serializer.validated_data['order_id']
        order = get_object_or_404(
            Order.objects.exclude(status__in=CLOSED_ORDER_STATUSES),
            id=order_id,
            user=request.user,
            payment_status=False,
        )
        try:
            mpesa = MpesaClient()
        except Exception:
            logger.exception('Could not initialise the M-Pesa client')
            return Response({
                'error': 'Payment processing failed'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Persist the attempt before talking to the provider, then store the
        # provider identifiers on the same row. The HTTP call stays outside
        # the atomic block so no database lock is held during network I/O.
        with db_transaction.atomic():
            # Re-read under the row lock: a cancel between the lookup above
            # and this create would otherwise let the STK push run for a
            # canceled order (its callback would then be refused).
            order = (
                Order.objects.select_for_update()
                .filter(
                    id=order_id,
                    user=request.user,
                    payment_status=False,
                )
                .exclude(status__in=CLOSED_ORDER_STATUSES)
                .first()
            )
            if order is None:
                return Response({
                    'error': 'Order is no longer payable'
                }, status=status.HTTP_400_BAD_REQUEST)
            payment = Transaction.objects.create(
                user=request.user,
                order=order,
                transaction_id=str(uuid.uuid4()),
                amount=order.total_amount,
                payment_method='MPESA',
                phone_number=phone_number,
                reference=f"Order-{order.id}",
                description=f"Payment for Order #{order.id}",
                status='pending',
            )
        try:
            response = mpesa.stk_push(
                phone_number=phone_number,
                # Daraja expects the amount as a decimal string.
                amount=str(order.total_amount),
                account_reference=f"Order-{order.id}",
                transaction_desc=f"Payment for Order #{order.id}"
            )
        except Exception:
            logger.exception('M-Pesa STK push failed for order %s', order.id)
            payment.status = 'failed'
            payment.save(update_fields=['status', 'updated_at'])
            return Response({
                'error': 'Payment processing failed'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        checkout_request_id = response.get('CheckoutRequestID')
        if str(response.get('ResponseCode')) != '0':
            payment.status = 'failed'
            payment.save(update_fields=['status', 'updated_at'])
            return Response({
                'error': 'Failed to initiate payment',
                'details': response.get('ResponseDescription')
            }, status=status.HTTP_400_BAD_REQUEST)
        if not checkout_request_id:
            payment.status = 'failed'
            payment.save(update_fields=['status', 'updated_at'])
            return Response({
                'error': 'Payment provider returned an invalid response'
            }, status=status.HTTP_502_BAD_GATEWAY)

        payment.merchant_request_id = response.get('MerchantRequestID')
        payment.checkout_request_id = str(checkout_request_id)
        payment.save(update_fields=[
            'merchant_request_id', 'checkout_request_id', 'updated_at',
        ])
        return Response({
            'message': 'Payment initiated',
            'transaction_id': str(payment.transaction_id),
            'checkout_request_id': payment.checkout_request_id,
            'status': 'pending',
        })

    @action(detail=False, methods=['post'])
    def verify_payment(self, request):
        serializer = PaymentVerificationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )
        transaction_id = serializer.validated_data['transaction_id']
        order_id = serializer.validated_data['order_id']
        order = get_object_or_404(
            Order,
            id=order_id,
            user=request.user,
        )
        if order.status in CLOSED_ORDER_STATUSES:
            return Response({
                'error': 'Order is no longer payable'
            }, status=status.HTTP_400_BAD_REQUEST)
        transaction = Transaction.objects.filter(
            transaction_id=transaction_id,
            user=request.user,
            amount=order.total_amount,
        ).first()
        if transaction is None:
            return Response({
                'error': 'Transaction not found'
            }, status=status.HTTP_404_NOT_FOUND)
        if transaction.order_id is not None:
            if transaction.order_id != order.id:
                return Response({
                    'error': 'Transaction not found'
                }, status=status.HTTP_404_NOT_FOUND)
        elif transaction.reference != f'Order-{order.id}':
            return Response({
                'error': 'Transaction not found'
            }, status=status.HTTP_404_NOT_FOUND)

        if transaction.payment_method.upper() == 'MPESA':
            payment_status = _query_provider_status(transaction)
            if payment_status is None:
                # The provider may still have the money: never mark the
                # attempt failed just because it is older than the timeout.
                return Response({
                    'status': _normalise_payment_status(transaction.status),
                    'message': 'Unable to confirm payment status with the provider',
                }, status=status.HTTP_502_BAD_GATEWAY)
            if payment_status == 'completed':
                # A failed attempt may still have taken the money (an earlier
                # ambiguous or forged failure): let the provider's answer
                # reconcile it.
                _mark_payment_completed(
                    transaction,
                    order,
                    request.user,
                    reconcile=transaction.status == 'failed',
                )
                transaction.refresh_from_db(fields=['status'])
                return Response({
                    'status': _normalise_payment_status(transaction.status),
                    'message': (
                        'Payment completed'
                        if transaction.status == 'completed'
                        else 'Payment could not be completed'
                    ),
                })

            if payment_status == 'failed':
                _fail_pending_transaction(transaction)

            return Response({
                'status': payment_status,
                'message': f'Payment {payment_status}',
            })

        # Non-provider methods (e.g. cash) keep the legacy timeout behaviour.
        if (
            transaction.status == 'pending'
            and (timezone.now() - transaction.timestamp).total_seconds() > PAYMENT_TIMEOUT_SECONDS
        ):
            _fail_pending_transaction(transaction)
            return Response({
                'status': 'failed',
                'message': 'Payment timeout. Please try again.'
            }, status=status.HTTP_408_REQUEST_TIMEOUT)

        payment_status = _normalise_payment_status(transaction.status)
        if payment_status == 'completed':
            _mark_payment_completed(transaction, order, request.user)
        return Response({
            'status': payment_status,
            'message': f'Payment {payment_status}',
        })

    @action(
        detail=True,
        methods=['post'],
        # Overriding the viewset permissions must not drop the per-login
        # 2FA check: a refund moves money out of the merchant account.
        permission_classes=[IsAppAdmin, TwoFactorVerified],
    )
    def refund(self, request, transaction_id=None):
        if not IsAppAdmin().has_permission(request, self):
            raise PermissionDenied
        # Staff can refund any transaction, so do not scope this to the
        # requesting user's queryset.
        transaction = get_object_or_404(
            Transaction, transaction_id=transaction_id
        )
        serializer = RefundSerializer(
            data=request.data,
            context={'transaction': transaction},
        )
        if not serializer.is_valid():
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )
        requested_amount = serializer.validated_data.get('amount')
        reason = serializer.validated_data['reason']

        order = transaction.order or _order_for_transaction(transaction)
        refund_request = None
        if order is not None:
            refund_request = (
                Refund.objects
                .filter(order=order, status='approved')
                .order_by('-created_at')
                .first()
            )
        # A charge flagged refund_required (late payment after cancel/delete,
        # duplicate payment) is already proven to be owed back; it does not
        # need a customer-initiated Refund request first.
        if refund_request is None and not transaction.refund_required:
            return Response({
                'error': 'No approved refund request exists for this order'
            }, status=status.HTTP_400_BAD_REQUEST)

        if transaction.payment_method.upper() != 'MPESA':
            return Response({
                'error': 'Refunds are only supported for M-Pesa transactions'
            }, status=status.HTTP_400_BAD_REQUEST)
        if not transaction.mpesa_receipt:
            return Response({
                'error': (
                    'No M-Pesa receipt is stored for this transaction, so a '
                    'reversal cannot be issued.'
                )
            }, status=status.HTTP_400_BAD_REQUEST)

        # Phase 1: claim the transaction under a row lock. Only one request
        # can ever reach Daraja, so concurrent refunds cannot double-refund.
        with db_transaction.atomic():
            locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
            if locked.status == 'refund_pending':
                return Response({
                    'error': 'A refund is already in progress'
                }, status=status.HTTP_409_CONFLICT)
            if locked.status == 'refunded':
                return Response({'message': 'Refund already processed'})
            if locked.status != 'completed' and not locked.refund_required:
                return Response({
                    'error': 'Only completed transactions can be refunded'
                }, status=status.HTTP_400_BAD_REQUEST)
            # Checked again under the lock: a concurrent partial refund may
            # have increased refunded_amount since the serializer ran.
            remaining = locked.amount - locked.refunded_amount
            amount = requested_amount if requested_amount is not None else remaining
            if amount > remaining:
                return Response({
                    'error': 'Refund amount exceeds the remaining refundable amount'
                }, status=status.HTTP_400_BAD_REQUEST)
            locked.status = 'refund_pending'
            locked.refund_amount = amount
            # Never let a delayed callback from a previous reversal match
            # this claim.
            locked.reversal_conversation_id = ''
            locked.reversal_originator_conversation_id = ''
            locked.save(update_fields=[
                'status', 'refund_amount', 'reversal_conversation_id',
                'reversal_originator_conversation_id', 'updated_at',
            ])
            PaymentAuditLog.objects.create(
                transaction=locked,
                order=order,
                action='refund_requested',
                actor=request.user,
                details={
                    'amount': str(amount),
                    'already_refunded': str(locked.refunded_amount),
                    'remaining_after': str(remaining - amount),
                    'reason': reason,
                    'refund_request': (
                        refund_request.id if refund_request else None
                    ),
                },
            )

        # Phase 2: talk to Daraja outside the lock/atomic block.
        try:
            mpesa = MpesaClient()
            refund_response = mpesa.process_refund(
                transaction_id=transaction.mpesa_receipt,
                amount=amount,
                remarks=reason,
            )
        except Exception:
            logger.exception('Refund processing error')
            refund_response = None

        if refund_response is None:
            # The request may or may not have reached Daraja. Keep the claim
            # so a retry cannot issue a second reversal; reconcile manually.
            logger.error(
                'Ambiguous reversal result for transaction %s; keeping it '
                'locked as refund_pending',
                transaction.transaction_id,
            )
            return Response({
                'error': (
                    'Refund status is unknown; the transaction is locked as '
                    'refund_pending for reconciliation'
                )
            }, status=status.HTTP_502_BAD_GATEWAY)

        if not refund_response.get('success'):
            # Daraja explicitly rejected the reversal: the payment is intact.
            with db_transaction.atomic():
                locked = Transaction.objects.select_for_update().get(
                    pk=transaction.pk
                )
                if locked.status == 'refund_pending':
                    locked.status = 'completed'
                    locked.save(update_fields=['status', 'updated_at'])
                    PaymentAuditLog.objects.create(
                        transaction=locked,
                        order=order,
                        action='refund_failed',
                        actor=request.user,
                        details={
                            'message': refund_response.get('message'),
                        },
                    )
            return Response({
                'error': 'Refund failed',
                'details': refund_response.get('message')
            }, status=status.HTTP_400_BAD_REQUEST)

        with db_transaction.atomic():
            locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
            locked.reversal_conversation_id = _bounded_text(
                refund_response.get('conversation_id'), 100
            )
            locked.reversal_originator_conversation_id = _bounded_text(
                refund_response.get('originator_conversation_id'), 100
            )
            locked.save(update_fields=[
                'reversal_conversation_id',
                'reversal_originator_conversation_id',
                'updated_at',
            ])
        return Response({
            'message': 'Refund request accepted; awaiting provider confirmation',
            'refund_id': refund_response.get('refund_id'),
        }, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'])
    def receipt(self, request, transaction_id=None):
        transaction = self.get_object()
        serializer = PaymentReceiptSerializer(transaction)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def history(self, request):
        transactions = self.get_queryset().order_by('-timestamp')
        page = self.paginate_queryset(transactions)
        if page is not None:
            serializer = PaymentHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = PaymentHistorySerializer(transactions, many=True)
        return Response(serializer.data)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([MpesaCallbackThrottle])
def mpesa_callback(request):
    """Handle an STK result callback.

    This endpoint is unauthenticated (the provider cannot send a bearer
    token) but every state change is verified: source IP allowlist, known
    pending transaction, matching amount and a provider-side status query.
    """
    if not _callback_ip_allowed(request):
        logger.warning(
            'Rejected M-Pesa callback from %s',
            request.META.get('REMOTE_ADDR'),
        )
        return Response(status=status.HTTP_403_FORBIDDEN)

    body = request.data.get('Body') if isinstance(request.data, dict) else None
    if isinstance(body, dict) and 'stkCallback' in body:
        callback_data = body.get('stkCallback')
    else:
        # The confirmation URL shares this handler and C2B confirmations do
        # not carry an STK result: acknowledge and log, never fail.
        if isinstance(request.data, dict) and request.data.get('TransID'):
            logger.info(
                'M-Pesa C2B confirmation for TransID=%s',
                request.data.get('TransID'),
            )
            return Response(status=status.HTTP_200_OK)
        return Response(status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(callback_data, dict):
        return Response(status=status.HTTP_400_BAD_REQUEST)
    checkout_request_id = callback_data.get('CheckoutRequestID')
    if not checkout_request_id:
        return Response(status=status.HTTP_400_BAD_REQUEST)

    transaction = Transaction.objects.filter(
        checkout_request_id=checkout_request_id
    ).first()
    if transaction is None:
        logger.warning(
            'M-Pesa callback for unknown CheckoutRequestID %s',
            checkout_request_id,
        )
        return Response(status=status.HTTP_200_OK)
    result_code = str(callback_data.get('ResultCode'))
    callback_amount = _callback_amount(callback_data)

    if transaction.status == 'completed':
        # A verified replay can still fill in a receipt lost in a race
        # (e.g. verify completed the payment before this callback arrived).
        if result_code == '0':
            _store_verified_receipt(transaction, callback_data)
        return Response(status=status.HTTP_200_OK)
    if transaction.status in ('refund_pending', 'refunded'):
        logger.info(
            'Ignoring M-Pesa callback for transaction %s in status %s',
            transaction.transaction_id,
            transaction.status,
        )
        return Response(status=status.HTTP_200_OK)
    if transaction.status == 'failed':
        # A late genuine success may reconcile a failure recorded earlier
        # from an ambiguous or forged failure callback.
        if result_code == '0' and _amount_matches(
            transaction.amount, callback_amount
        ):
            provider_status = _query_provider_status(transaction)
            if provider_status == 'completed':
                receipt = _callback_receipt(callback_data)
                order = _order_for_transaction(transaction)
                if order is not None:
                    _mark_payment_completed(
                        transaction,
                        order,
                        transaction.user,
                        mpesa_receipt=receipt,
                        reconcile=True,
                    )
                else:
                    # The order was deleted after the attempt failed: the
                    # charge is real, so keep it refundable.
                    _record_refund_required(
                        transaction, None, receipt, 'order_missing'
                    )
            elif provider_status in (None, 'pending'):
                # Daraja is unreachable or undecided: keep the success
                # evidence instead of dropping it, and reconcile it later.
                _record_unverified_success(transaction, callback_data)
        return Response(status=status.HTTP_200_OK)

    # From here the attempt is pending.
    if result_code != '0':
        # Never trust a failure body alone: a forged failure would block a
        # later genuine success. Confirm with the provider first.
        provider_status = _query_provider_status(transaction)
        if provider_status == 'completed':
            order = _order_for_transaction(transaction)
            if order is not None:
                _mark_payment_completed(
                    transaction,
                    order,
                    transaction.user,
                    mpesa_receipt=_callback_receipt(callback_data),
                )
        elif provider_status == 'failed':
            _fail_pending_transaction(transaction)
        else:
            logger.warning(
                'Unverified failure callback for %s; leaving it pending',
                transaction.transaction_id,
            )
        return Response(status=status.HTTP_200_OK)

    if not _amount_matches(transaction.amount, callback_amount):
        # Never apply this callback, but do not silently drop it either: the
        # customer may have paid a different amount, so keep the raw body for
        # reconciliation (an operator can refund or correct the order).
        logger.error(
            'M-Pesa callback amount %r does not match transaction %s amount %s',
            callback_amount,
            transaction.transaction_id,
            transaction.amount,
        )
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=transaction.order,
            action='amount_mismatch',
            details={
                'expected_amount': str(transaction.amount),
                'callback_amount': _bounded_text(callback_amount, 50),
                'mpesa_receipt': _callback_receipt(callback_data) or '',
                'raw_body': _bounded_body(callback_data),
            },
        )
        return Response(status=status.HTTP_200_OK)

    provider = _query_provider_payment(transaction)
    if provider is None:
        return Response(status=status.HTTP_502_BAD_GATEWAY)

    if provider['status'] != 'completed':
        logger.warning(
            'M-Pesa callback reported success but provider status is %r for %s',
            provider['status'],
            transaction.transaction_id,
        )
        return Response(status=status.HTTP_200_OK)

    receipt = _callback_receipt(callback_data)
    provider_receipt = provider.get('receipt')
    if provider_receipt and receipt and provider_receipt != receipt:
        # Daraja's own record contradicts the unauthenticated body: never
        # store the body value (the replay path applies the same check).
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=transaction.order,
            action='receipt_mismatch',
            details={
                'reason': 'provider_receipt_mismatch',
                'previous_receipt': transaction.mpesa_receipt,
                'mpesa_receipt': receipt,
                'provider_receipt': provider_receipt,
                'raw_body': _bounded_body(callback_data),
            },
        )
    # When Daraja sent its own receipt, it wins over the body.
    receipt = provider_receipt or receipt
    order = _order_for_transaction(transaction)
    if order is None:
        # The money was taken but the order is gone: keep the receipt and
        # make the charge refundable instead of dropping it.
        logger.error(
            'M-Pesa callback matched transaction %s but no matching order was found',
            transaction.transaction_id,
        )
        _record_refund_required(
            transaction, None, receipt, 'order_missing'
        )
        return Response(status=status.HTTP_200_OK)

    _mark_payment_completed(
        transaction,
        order,
        transaction.user,
        mpesa_receipt=receipt,
    )
    return Response(status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([MpesaValidationThrottle])
def mpesa_validation(request):
    """Handle an M-Pesa validation callback.

    Validation callbacks only ask whether the payment should be accepted;
    they never carry an STK result and must not change transaction state.
    """
    if not _callback_ip_allowed(request):
        logger.warning(
            'Rejected M-Pesa validation callback from %s',
            request.META.get('REMOTE_ADDR'),
        )
        return Response(status=status.HTTP_403_FORBIDDEN)
    payload = request.data if isinstance(request.data, dict) else {}
    logger.info(
        'M-Pesa validation callback for TransID=%s amount=%s',
        payload.get('TransID'),
        payload.get('TransAmount'),
    )
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([MpesaReversalCallbackThrottle])
def mpesa_reversal_callback(request):
    """Handle an M-Pesa reversal (refund) result callback.

    The result does not carry a CheckoutRequestID, so it must not be routed
    through the STK handler. The callback is unauthenticated, so it only
    locates a claim: its ConversationID (or OriginatorConversationID) must
    match the Daraja-issued ids of the in-flight reversal, its TransactionID
    must match the stored receipt, and a successful result is only applied
    after the provider confirms the reversal. A rejected result reopens the
    claim; a timeout or unconfirmed success keeps it for a later callback.
    """
    if not _callback_ip_allowed(request):
        logger.warning(
            'Rejected M-Pesa reversal callback from %s',
            request.META.get('REMOTE_ADDR'),
        )
        return Response(status=status.HTTP_403_FORBIDDEN)
    result = request.data.get('Result') if isinstance(request.data, dict) else None
    if not isinstance(result, dict):
        logger.warning('Malformed M-Pesa reversal callback')
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
    # The callback is unauthenticated: every value copied into an audit row
    # is bounded to the stored field sizes. Daraja may send either id field,
    # so both are kept separate and both are matched.
    conversation_id = _bounded_text(result.get('ConversationID'), 100)
    originator_id = _bounded_text(result.get('OriginatorConversationID'), 100)
    callback_id = conversation_id or originator_id
    result_code = _bounded_text(result.get('ResultCode'), 20)
    # Daraja uses ResultType 1 for a queue timeout; a timeout is not a
    # rejection and must not release the refund claim. Match the description
    # too, including "timed out", because ResultType is not always present.
    result_desc = str(result.get('ResultDesc') or '').lower()
    is_timeout = (
        str(result.get('ResultType', '0')) == '1'
        or 'timeout' in result_desc
        or 'timed out' in result_desc
    )
    logger.info(
        'M-Pesa reversal callback ConversationID=%s OriginatorConversationID=%s '
        'ResultCode=%s TransactionID=%s',
        conversation_id,
        originator_id,
        result.get('ResultCode'),
        result.get('TransactionID'),
    )
    result_transaction_id = _bounded_text(result.get('TransactionID'), 50)
    transaction = None
    matched_by = 'conversation_id' if conversation_id else 'originator_conversation_id'
    if callback_id:
        transaction = Transaction.objects.filter(
            Q(reversal_conversation_id=callback_id)
            | Q(reversal_originator_conversation_id=callback_id)
        ).first()
    if transaction is None and result_transaction_id:
        # Daraja does not always echo the ids. While a refund is in flight
        # the stored receipt still identifies the claim; the checks under
        # the lock below decide whether the callback is really for it.
        transaction = (
            Transaction.objects.filter(
                status='refund_pending',
                mpesa_receipt=result_transaction_id,
            )
            .order_by('-updated_at')
            .first()
        )
        matched_by = 'mpesa_receipt'
    if transaction is None:
        logger.warning(
            'M-Pesa reversal callback for unknown conversation ids %s/%s',
            conversation_id,
            originator_id,
        )
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
    logger.info(
        'M-Pesa reversal callback matched transaction %s by %s',
        transaction.transaction_id,
        matched_by,
    )

    # Resolve the order before locking and lock it first: the cancel path
    # locks Order then Transaction, so the reverse could deadlock.
    order = transaction.order or _order_for_transaction(transaction)
    order_id = order.pk if order is not None else None
    callback_ids = {conversation_id, originator_id}
    with db_transaction.atomic():
        locked_order = (
            Order.objects.select_for_update().filter(pk=order_id).first()
            if order_id is not None
            else None
        )
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.status != 'refund_pending':
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        # The callback is unauthenticated: it may locate a claim (even by
        # receipt) but only the Daraja-issued ids of the in-flight reversal
        # prove it belongs to that claim.
        if not _reversal_callback_matches(locked, callback_ids):
            logger.warning(
                'Ignoring reversal callback %s/%s: it does not carry the '
                'conversation id of the in-flight reversal for transaction %s',
                conversation_id,
                originator_id,
                locked.transaction_id,
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        # Re-checked under the lock: a new claim may have started between the
        # lookup above and this lock, and a delayed callback for an earlier
        # reversal must never settle it (that would count it twice).
        if _reversal_already_settled(locked, callback_ids):
            logger.warning(
                'Ignoring reversal callback %s/%s: it belongs to an earlier '
                'reversal of transaction %s',
                conversation_id,
                originator_id,
                locked.transaction_id,
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        # The callback is unauthenticated: only accept it when it refers to
        # the M-Pesa receipt stored for this transaction.
        if (
            not locked.mpesa_receipt
            or result_transaction_id != locked.mpesa_receipt
        ):
            logger.warning(
                'Reversal callback TransactionID %r does not match the stored '
                'receipt for transaction %s',
                result_transaction_id,
                locked.transaction_id,
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if is_timeout:
            # The reversal may still complete after a timeout. Keep the
            # claim so a later success callback can finalise it and a retry
            # cannot issue a second reversal.
            PaymentAuditLog.objects.create(
                transaction=locked,
                order=locked_order,
                action='refund_timeout',
                details={
                    **_settlement_ids(
                        locked, conversation_id, originator_id
                    ),
                    'result_code': result_code,
                    'result_desc': _bounded_text(result.get('ResultDesc')),
                },
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if result_code != '0':
            # Reversal rejected: the payment remains valid.
            _reopen_refund(
                locked,
                locked_order,
                source='reversal_callback',
                action='refund_failed',
                details={
                    **_settlement_ids(
                        locked, conversation_id, originator_id
                    ),
                    'result_code': result_code,
                    'result_desc': _bounded_text(result.get('ResultDesc')),
                    'matched_by': matched_by,
                },
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        settled = locked

    # A success body is not proof of a reversal: Daraja must confirm it, the
    # same way the STK callback resolves success through the provider. The
    # query uses the stored receipt and conversation id, never body values,
    # and runs outside the row lock (network I/O). Anything but a definitive
    # "reversed" keeps the claim open so a later genuine failure callback can
    # still be applied.
    provider_status, provider_result = _query_reversal_status(settled)
    if provider_status != 'reversed':
        logger.warning(
            'Reversal callback for transaction %s not confirmed by the '
            'provider (status=%s); keeping the claim',
            settled.transaction_id,
            provider_status,
        )
        PaymentAuditLog.objects.create(
            transaction=settled,
            order=locked_order,
            action='refund_unverified',
            details={
                **_settlement_ids(
                    settled, conversation_id, originator_id
                ),
                'result_code': result_code,
                'provider_status': provider_status,
                'provider_message': _bounded_text(
                    (provider_result or {}).get('message')
                ),
                'matched_by': matched_by,
            },
        )
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})

    # The provider confirmed the reversal: settle exactly once. Re-validate
    # under the lock because another callback or the reconcile command may
    # have changed the claim while the provider was queried.
    with db_transaction.atomic():
        locked_order = (
            Order.objects.select_for_update().filter(pk=order_id).first()
            if order_id is not None
            else None
        )
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.status != 'refund_pending':
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if not _reversal_callback_matches(locked, callback_ids):
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if _reversal_already_settled(locked, callback_ids):
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if (
            not locked.mpesa_receipt
            or result_transaction_id != locked.mpesa_receipt
        ):
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        # The reversal callback carries no amount: accumulate what was
        # claimed so partial refunds add up instead of resetting.
        refunded_now = locked.refund_amount
        if refunded_now is None:
            refunded_now = locked.amount - locked.refunded_amount
        _finalise_refund(
            locked,
            locked_order,
            refunded_now,
            source='reversal_callback',
            details={
                **_settlement_ids(
                    locked, conversation_id, originator_id
                ),
                'result_code': result_code,
                'matched_by': matched_by,
                'provider_status': provider_status,
            },
        )
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([MpesaStatusResultThrottle])
def mpesa_status_result(request):
    """Handle the asynchronous result of a transaction status query.

    ResultCode 0 only means the query ran, not that a payment or reversal
    succeeded, so this handler never changes payment state. It records the
    answer (and any definitive reversal status) so an operator can settle a
    stuck refund with ``manage.py reconcile_refunds --resolve``.
    """
    if not _callback_ip_allowed(request):
        logger.warning(
            'Rejected M-Pesa status result from %s',
            request.META.get('REMOTE_ADDR'),
        )
        return Response(status=status.HTTP_403_FORBIDDEN)
    result = request.data.get('Result') if isinstance(request.data, dict) else None
    if not isinstance(result, dict):
        logger.warning('Malformed M-Pesa status result')
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
    receipt = str(result.get('TransactionID') or '')[:100]
    transaction = None
    if receipt:
        transaction = (
            Transaction.objects.filter(mpesa_receipt=receipt)
            .order_by('-updated_at')
            .first()
        )
    # Keep a bounded, structured summary: the endpoint is unauthenticated
    # and every string here comes from the caller.
    PaymentAuditLog.objects.create(
        transaction=transaction,
        order=transaction.order if transaction is not None else None,
        action='refund_status_result',
        details={
            'reversal_status': reversal_status_from_result(result),
            'result_code': str(result.get('ResultCode') or '')[:20],
            'result_desc': str(result.get('ResultDesc') or '')[:255],
            'conversation_id': str(result.get('ConversationID') or '')[:100],
            'originator_conversation_id': str(
                result.get('OriginatorConversationID') or ''
            )[:100],
            'transaction_id': receipt,
            'raw_result': _bounded_body(result),
        },
    )
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
