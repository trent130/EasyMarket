import logging
import uuid

from django.db import transaction as db_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from orders.models import Order, Refund
from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import PaymentAuditLog, Transaction
from ..mpesa import MpesaClient
from ..serializers import (
    MpesaPaymentSerializer,
    PaymentHistorySerializer,
    PaymentReceiptSerializer,
    PaymentVerificationSerializer,
    RefundSerializer,
    TransactionSerializer,
)
from .common import (
    CLOSED_ORDER_STATUSES,
    PAYMENT_TIMEOUT_SECONDS,
    _bounded_text,
    _normalise_payment_status,
    _order_for_transaction,
)
from .payment_state import (
    _fail_pending_transaction,
    _mark_payment_completed,
    _query_provider_status,
)

logger = logging.getLogger(__name__)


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
