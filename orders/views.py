import uuid
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction as db_transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from users.pagination import StandardPagination
from users.permissions import TwoFactorVerified, is_admin_user

from .models import Order
from .serializers import (
    OrderAdminUpdateSerializer,
    OrderCancellationSerializer,
    OrderCreateSerializer,
    OrderDetailSerializer,
    OrderTrackingSerializer,
    OrderUpdateSerializer,
)


def _payment_attempt_ttl_seconds():
    return getattr(settings, 'PAYMENT_ATTEMPT_TTL_SECONDS', 24 * 60 * 60)


def _active_payment_attempts(order):
    """Attempts that must still block closing or deleting the order.

    A pending attempt only blocks while it is fresh. After the TTL it is
    considered stale (the expiry command resolves it with the provider), so
    an unreachable provider can no longer keep the order open forever. An
    in-flight refund always blocks.
    """
    cutoff = timezone.now() - timedelta(seconds=_payment_attempt_ttl_seconds())
    return order.transactions.filter(
        Q(status='refund_pending')
        | Q(status='pending', timestamp__gte=cutoff)
    )


def _has_refundable_charge(order):
    """Whether deleting the order would lose track of money taken.

    Paid orders and unreversed / still-refundable charges must be refunded
    (or kept) before the order disappears.
    """
    return (
        order.payment_status
        or order.transactions.filter(
            Q(status__in=['completed', 'refund_pending'])
            | (Q(refund_required=True) & ~Q(status='refunded'))
        ).exists()
    )


def _queue_refund_after_cancel(order):
    """Leave a refund request behind when an already-paid order is closed.

    The customer has paid but the order is canceled, so the money must go
    back. Creating the pending Refund puts it in the admin queue instead of
    leaving it to manual intervention. Idempotent: an already open request
    is reused rather than duplicated.
    """
    if not order.payment_status:
        return
    order.create_refund_request(
        'Order canceled after payment; refund required.'
    )


def _parse_iso_date(value, field):
    """Parse an ISO date query parameter, rejecting malformed input with 400."""
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError({field: 'Expected an ISO date (YYYY-MM-DD).'})


def _expire_stale_attempts(order):
    """Fail pending attempts past the TTL so the order can be closed.

    A charge that still succeeds afterwards is recorded as refund_required
    by the payment callback, so releasing the stock here cannot strand money.
    """
    cutoff = timezone.now() - timedelta(seconds=_payment_attempt_ttl_seconds())
    expired = 0
    for attempt in order.transactions.select_for_update().filter(
        status='pending', timestamp__lt=cutoff
    ):
        attempt.status = 'failed'
        attempt.save(update_fields=['status', 'updated_at'])
        expired += 1
    return expired


class OrderViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, TwoFactorVerified]
    pagination_class = StandardPagination

    def get_queryset(self):
        queryset = (
            Order.objects
            .select_related('user', 'shipping_address')
            .prefetch_related('items__product')
            .order_by('-created_at')
        )
        params = self.request.query_params

        # Admins may inspect another customer's orders (the dashboard
        # customers page sends ?user=<id>); everyone else is scoped to their
        # own orders.
        requested_user = params.get('user')
        if requested_user and is_admin_user(self.request.user):
            try:
                requested_uuid = uuid.UUID(str(requested_user))
            except (TypeError, ValueError):
                raise ValidationError({'user': 'Must be a user id.'})
            queryset = queryset.filter(user_id=requested_uuid)
        else:
            queryset = queryset.filter(user=self.request.user)

        status_filter = params.get('status')
        if status_filter:
            if status_filter not in {choice for choice, _ in Order.STATUS_CHOICES}:
                raise ValidationError({'status': 'Unknown order status.'})
            queryset = queryset.filter(status=status_filter)

        search = params.get('search')
        if search:
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(items__product__title__icontains=search)
            ).distinct()

        start_date = params.get('start_date')
        if start_date:
            queryset = queryset.filter(
                created_at__date__gte=_parse_iso_date(start_date, 'start_date')
            )

        end_date = params.get('end_date')
        if end_date:
            queryset = queryset.filter(
                created_at__date__lte=_parse_iso_date(end_date, 'end_date')
            )

        return queryset

    def get_serializer_class(self):
        if self.action == 'create':
            return OrderCreateSerializer
        if self.action in ('update', 'partial_update'):
            if self.request.user.is_staff:
                return OrderAdminUpdateSerializer
            return OrderUpdateSerializer
        if self.action == 'track':
            return OrderTrackingSerializer
        return OrderDetailSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        detail = OrderDetailSerializer(serializer.instance, context={'request': request})
        return Response(detail.data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        order = self.get_object()
        if order.status not in ('pending', 'canceled'):
            return Response(
                {'error': 'Only pending or canceled orders can be deleted.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with db_transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            _expire_stale_attempts(order)
            if _active_payment_attempts(order).exists():
                # Deleting would orphan an in-flight payment (the FK is
                # SET_NULL) and its callback could no longer be reconciled.
                return Response(
                    {'error': 'Cannot delete an order with a payment in progress.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if _has_refundable_charge(order):
                # Refunds and payment audit rows are PROTECTed: deleting the
                # order would drop the payment evidence. The customer's money
                # must be returned first.
                return Response(
                    {'error': 'Cannot delete an order with a completed payment; refund it first.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                with db_transaction.atomic():
                    if order.status != 'canceled':
                        order.release_reserved_stock()
                    order.delete()
            except ProtectedError:
                # Refund rows are PROTECTed; the savepoint also rolled back
                # the stock release.
                return Response(
                    {'error': 'Cannot delete an order with refund or audit records. Resolve them first.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_update(self, serializer):
        previous_status = serializer.instance.status
        with db_transaction.atomic():
            locked = Order.objects.select_for_update().get(
                pk=serializer.instance.pk
            )
            if (
                locked.status != 'canceled'
                and serializer.validated_data.get('status') == 'canceled'
            ):
                _expire_stale_attempts(locked)
                if _active_payment_attempts(locked).exists():
                    raise ValidationError(
                        {'error': 'Cannot cancel an order with a payment in progress.'}
                    )
            serializer.instance = locked
            order = serializer.save()
            if previous_status != 'canceled' and order.status == 'canceled':
                order.release_reserved_stock()
                _queue_refund_after_cancel(order)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        order = self.get_object()
        serializer = OrderCancellationSerializer(
            data=request.data,
            context={'order': order},
        )
        serializer.is_valid(raise_exception=True)
        with db_transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            _expire_stale_attempts(order)
            if _active_payment_attempts(order).exists():
                # A late STK approval would otherwise charge the customer for
                # a canceled order with released stock.
                return Response(
                    {'error': 'Cannot cancel an order with a payment in progress.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            order.status = 'canceled'
            order.cancellation_reason = serializer.validated_data['reason']
            order.save(update_fields=['status', 'cancellation_reason'])
            order.release_reserved_stock()
            _queue_refund_after_cancel(order)
        order.send_cancellation_notification()
        return Response(OrderDetailSerializer(order, context={'request': request}).data)

    @action(detail=True, methods=['get'])
    def track(self, request, pk=None):
        order = self.get_object()
        return Response(OrderTrackingSerializer(order).data)

    @action(detail=True, methods=['post'])
    def confirm_delivery(self, request, pk=None):
        order = self.get_object()
        if order.status != 'shipped':
            return Response(
                {'error': 'Order is not in shipped status.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        order.status = 'delivered'
        order.save(update_fields=['status'])
        order.send_delivery_confirmation()
        return Response(OrderDetailSerializer(order, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def history(self, request):
        orders = self.get_queryset()
        page = self.paginate_queryset(orders)
        if page is not None:
            return self.get_paginated_response(
                OrderDetailSerializer(page, many=True, context={'request': request}).data
            )
        return Response(OrderDetailSerializer(orders, many=True, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def stats(self, request):
        counts = (
            self.get_queryset()
            # get_queryset() orders by created_at; without clearing it the
            # ordering column joins the GROUP BY and every status is split
            # into one row per order (the loop below would keep only the last).
            .order_by()
            .values('status')
            .annotate(count=Count('id'))
        )
        result = {
            'total': 0,
            'pending': 0, 'processing': 0, 'shipped': 0,
            'delivered': 0, 'canceled': 0, 'refunded': 0, 'returned': 0,
        }
        for row in counts:
            key = row['status']
            if key in result:
                result[key] = row['count']
            result['total'] += row['count']
        return Response(result)

    @action(detail=True, methods=['get'])
    def invoice(self, request, pk=None):
        order = self.get_object()
        if not order.is_paid:
            return Response(
                {'error': 'Cannot generate invoice for unpaid order.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        pdf_bytes = order.generate_invoice()
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="invoice_{order.id}.pdf"'
        return response

    @action(detail=True, methods=['post'])
    def request_refund(self, request, pk=None):
        order = self.get_object()
        with db_transaction.atomic():
            # Serialise with the cancel/admin paths that also create refunds:
            # the open-refund check and the insert must not interleave.
            order = Order.objects.select_for_update().get(pk=order.pk)
            existing = order.open_refund_request()
            if existing is not None:
                # 200 rather than 409: the request is idempotent, so a client
                # retrying after a timeout can read the id from a success
                # response instead of treating the retry as a failure.
                return Response({
                    'status': 'Refund already open.',
                    'refund_id': existing.id,
                    'created': False,
                })
            if not order.can_request_refund:
                return Response(
                    {'error': 'Refund cannot be requested for this order.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            reason = request.data.get('reason', '').strip()
            if not reason:
                return Response(
                    {'error': 'Refund reason is required.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            refund, created = order.get_or_create_refund_request(reason)
        if not created:
            # A concurrent request won the insert between our checks.
            return Response({
                'status': 'Refund already open.',
                'refund_id': refund.id,
                'created': False,
            })
        return Response({
            'status': 'Refund requested.',
            'refund_id': refund.id,
            'created': True,
        })

    @action(detail=True, methods=['get'])
    def payment_status(self, request, pk=None):
        order = self.get_object()
        return Response({
            'payment_status': order.payment_status,
            'payment_method': order.payment_method,
            'is_paid': order.is_paid,
            'payment_date': order.payment_date,
        })
