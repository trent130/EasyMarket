import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction as db_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response

from orders.models import Order, Refund

from .models import PaymentAuditLog, Transaction
from .mpesa import MpesaClient
from .serializers import (
    MpesaPaymentSerializer,
    # CardPaymentSerializer,
    TransactionSerializer,
    PaymentVerificationSerializer,
    RefundSerializer,
    PaymentReceiptSerializer,
    PaymentHistorySerializer
)

logger = logging.getLogger(__name__)

PAYMENT_TIMEOUT_SECONDS = 120


def _normalise_payment_status(value):
    """Map provider and model status values to the public API contract."""
    normalised = str(value or '').strip().lower()
    if normalised in {'completed', 'success', 'succeeded'}:
        return 'completed'
    if normalised in {'failed', 'timeout', 'timed_out', 'cancelled', 'canceled'}:
        return 'failed'
    return 'pending'


def _mark_payment_completed(transaction, order, user):
    """Persist payment and order completion as one database transaction.

    Returns True when this call completed the payment and False when the
    transaction was already completed (idempotent replay) or is no longer
    pending.
    """
    completed_at = timezone.now()
    with db_transaction.atomic():
        locked_transaction = Transaction.objects.select_for_update().get(
            id=transaction.id,
            user=user,
        )
        if locked_transaction.status != 'pending':
            return False
        locked_order = Order.objects.select_for_update().get(
            id=order.id,
            user=user,
        )

        locked_transaction.status = 'completed'
        locked_transaction.save(update_fields=['status', 'updated_at'])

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
    metadata = callback_data.get('CallbackMetadata') or {}
    for item in metadata.get('Item') or []:
        if item.get('Name') == 'Amount':
            return item.get('Value')
    return None


def _amount_matches(expected, value):
    try:
        return Decimal(str(value)) == expected
    except (InvalidOperation, TypeError, ValueError):
        return False


def _callback_ip_allowed(request):
    """Check the source IP against the optional env-configured allowlist."""
    allowlist = getattr(settings, 'MPESA_CALLBACK_IP_ALLOWLIST', None) or []
    if not allowlist:
        return True
    return request.META.get('REMOTE_ADDR') in allowlist


def _release_order_stock(order):
    try:
        order.release_reserved_stock()
    except Exception:  # never let stock cleanup break payment bookkeeping
        logger.exception('Could not release reserved stock for order %s', order.pk)


def _fail_pending_transaction(transaction):
    """Mark a pending transaction failed and release its order's stock."""
    with db_transaction.atomic():
        locked = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if locked.status != 'pending':
            return False
        locked.status = 'failed'
        locked.save(update_fields=['status', 'updated_at'])
        order = locked.order
        if order is not None and not order.payment_status:
            _release_order_stock(order)
        return True


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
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
            Order,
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

        error_response = None
        # Create the attempt first so a provider failure is recorded and
        # provider identifiers can be stored on the same row afterwards.
        with db_transaction.atomic():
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
                error_response = Response({
                    'error': 'Payment processing failed'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            else:
                checkout_request_id = response.get('CheckoutRequestID')
                if str(response.get('ResponseCode')) != '0':
                    payment.status = 'failed'
                    payment.save(update_fields=['status', 'updated_at'])
                    error_response = Response({
                        'error': 'Failed to initiate payment',
                        'details': response.get('ResponseDescription')
                    }, status=status.HTTP_400_BAD_REQUEST)
                elif not checkout_request_id:
                    payment.status = 'failed'
                    payment.save(update_fields=['status', 'updated_at'])
                    error_response = Response({
                        'error': 'Payment provider returned an invalid response'
                    }, status=status.HTTP_502_BAD_GATEWAY)
                else:
                    payment.merchant_request_id = response.get('MerchantRequestID')
                    payment.checkout_request_id = str(checkout_request_id)
                    payment.save(update_fields=[
                        'merchant_request_id', 'checkout_request_id', 'updated_at',
                    ])

        if error_response is not None:
            return error_response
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
            try:
                mpesa = MpesaClient()
                provider_status = mpesa.check_payment_status(
                    transaction.checkout_request_id
                )
            except Exception:
                # The provider may still have the money: never mark the
                # attempt failed just because it is older than the timeout.
                logger.exception(
                    'Could not confirm M-Pesa status for transaction %s',
                    transaction.transaction_id,
                )
                return Response({
                    'status': _normalise_payment_status(transaction.status),
                    'message': 'Unable to confirm payment status with the provider',
                }, status=status.HTTP_502_BAD_GATEWAY)
            payment_status = _normalise_payment_status(provider_status)
            if payment_status == 'completed':
                _mark_payment_completed(transaction, order, request.user)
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
        permission_classes=[IsAdminUser],
    )
    def refund(self, request, transaction_id=None):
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
        amount = serializer.validated_data.get('amount', transaction.amount)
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
        if refund_request is None:
            return Response({
                'error': 'No approved refund request exists for this order'
            }, status=status.HTTP_400_BAD_REQUEST)

        if transaction.payment_method.upper() != 'MPESA':
            return Response({
                'error': 'Refunds are only supported for M-Pesa transactions'
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            mpesa = MpesaClient()
            refund_response = mpesa.process_refund(
                transaction_id=transaction.transaction_id,
                amount=amount,
                remarks=reason
            )
        except Exception:
            logger.exception('Refund processing error')
            return Response({
                'error': 'Refund processing failed'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if not refund_response.get('success'):
            return Response({
                'error': 'Refund failed',
                'details': refund_response.get('message')
            }, status=status.HTTP_400_BAD_REQUEST)

        with db_transaction.atomic():
            locked_transaction = Transaction.objects.select_for_update().get(
                pk=transaction.pk
            )
            if locked_transaction.status == 'refunded':
                return Response({
                    'message': 'Refund already processed',
                    'refund_id': refund_response.get('refund_id')
                })
            if locked_transaction.status != 'completed':
                return Response({
                    'error': 'Only completed transactions can be refunded'
                }, status=status.HTTP_400_BAD_REQUEST)
            locked_transaction.status = 'refunded'
            locked_transaction.save(update_fields=['status', 'updated_at'])

            if order is not None:
                locked_order = Order.objects.select_for_update().get(pk=order.pk)
                locked_order.status = 'refunded'
                locked_order.save(update_fields=['status', 'updated_at'])

            PaymentAuditLog.objects.create(
                transaction=locked_transaction,
                order=order,
                action='refund_processed',
                actor=request.user,
                details={
                    'amount': str(amount),
                    'reason': reason,
                    'refund_id': refund_response.get('refund_id'),
                },
            )
        return Response({
            'message': 'Refund processed successfully',
            'refund_id': refund_response.get('refund_id')
        })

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

    callback_data = request.data.get('Body', {}).get('stkCallback', {})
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
    if transaction.status != 'pending':
        # Replay or late callback: acknowledge without touching state.
        logger.info(
            'Ignoring M-Pesa callback for transaction %s in status %s',
            transaction.transaction_id,
            transaction.status,
        )
        return Response(status=status.HTTP_200_OK)

    result_code = callback_data.get('ResultCode')
    if str(result_code) != '0':
        _fail_pending_transaction(transaction)
        return Response(status=status.HTTP_200_OK)

    callback_amount = _callback_amount(callback_data)
    if not _amount_matches(transaction.amount, callback_amount):
        logger.error(
            'M-Pesa callback amount %r does not match transaction %s amount %s',
            callback_amount,
            transaction.transaction_id,
            transaction.amount,
        )
        return Response(status=status.HTTP_200_OK)

    order = _order_for_transaction(transaction)
    if order is None:
        logger.error(
            'M-Pesa callback matched transaction %s but no matching order was found',
            transaction.transaction_id,
        )
        return Response(status=status.HTTP_200_OK)

    try:
        provider_status = MpesaClient().check_payment_status(
            transaction.checkout_request_id
        )
    except Exception:
        logger.exception(
            'Could not confirm M-Pesa status for transaction %s',
            transaction.transaction_id,
        )
        return Response(status=status.HTTP_502_BAD_GATEWAY)

    if _normalise_payment_status(provider_status) != 'completed':
        logger.warning(
            'M-Pesa callback reported success but provider status is %r for %s',
            provider_status,
            transaction.transaction_id,
        )
        return Response(status=status.HTTP_200_OK)

    _mark_payment_completed(transaction, order, transaction.user)
    return Response(status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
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
    logger.info(
        'M-Pesa validation callback for TransID=%s amount=%s',
        request.data.get('TransID'),
        request.data.get('TransAmount'),
    )
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


@api_view(['POST'])
@permission_classes([AllowAny])
def mpesa_reversal_callback(request):
    """Handle an M-Pesa reversal (refund) result callback.

    The result does not carry a CheckoutRequestID, so it must not be routed
    through the STK handler. It is acknowledged and logged; the refund state
    is updated by the authenticated refund action.
    """
    if not _callback_ip_allowed(request):
        logger.warning(
            'Rejected M-Pesa reversal callback from %s',
            request.META.get('REMOTE_ADDR'),
        )
        return Response(status=status.HTTP_403_FORBIDDEN)
    result = request.data.get('Result', {})
    logger.info(
        'M-Pesa reversal callback ConversationID=%s ResultCode=%s TransactionID=%s',
        result.get('ConversationID'),
        result.get('ResultCode'),
        result.get('TransactionID'),
    )
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
