import logging

from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ..models import PaymentAuditLog, Transaction
from .common import (
    _amount_matches,
    _bounded_body,
    _bounded_text,
    _callback_amount,
    _callback_ip_allowed,
    _callback_receipt,
    _order_for_transaction,
)
from .payment_state import (
    _fail_pending_transaction,
    _mark_payment_completed,
    _query_provider_payment,
    _query_provider_status,
    _record_refund_required,
    _record_unverified_success,
    _store_verified_receipt,
)
from .throttles import MpesaCallbackThrottle, MpesaValidationThrottle

logger = logging.getLogger(__name__)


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
