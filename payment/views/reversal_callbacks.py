import logging

from django.db import transaction as db_transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from orders.models import Order

from ..models import PaymentAuditLog, Transaction
from ..mpesa import reversal_status_from_result
from .common import (
    _bounded_body,
    _bounded_text,
    _callback_ip_allowed,
    _order_for_transaction,
)
from .refunds import (
    _finalise_refund,
    _query_reversal_status,
    _reopen_refund,
    _reversal_already_settled,
    _reversal_callback_matches,
    _settlement_ids,
)
from .throttles import (
    MpesaReversalCallbackThrottle,
    MpesaStatusResultThrottle,
)

logger = logging.getLogger(__name__)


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
