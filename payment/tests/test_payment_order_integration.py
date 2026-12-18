from unittest.mock import patch

import pytest

from orders.models import Order
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
    TransactionFactory,
)

from .helpers import _callback_payload

pytestmark = pytest.mark.django_db


class TestPaymentOrderIntegration:
    """Stock reservations and order state follow the payment lifecycle."""

    def test_paid_order_consumes_the_stock_reservation(self, client, jwt_client_factory):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        created = jwt_client_factory(user).post(
            '/api/orders/orders/',
            {
                'items': [{'product_id': product.id, 'quantity': 2}],
                'payment_method': 'MPESA',
            },
            content_type='application/json',
        )
        assert created.status_code == 201
        order = Order.objects.get(id=created.json()['id'])
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CALLBACK-CONSUME',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed',
                'receipt': 'MPESA-RECEIPT',
            }
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-CONSUME', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        order.refresh_from_db()
        product.refresh_from_db()
        assert order.payment_status is True
        assert order.stock_reserved is False
        # The reservation became a sale: both counters drop by the quantity.
        assert product.stock == 3
        assert product.reserved_stock == 0

    def test_cancel_is_refused_while_a_payment_is_pending(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='pending')
        TransactionFactory(user=user, order=order, status='pending')

        response = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/cancel/',
            {'reason': 'Changed my mind'},
            content_type='application/json',
        )

        assert response.status_code == 400
        order.refresh_from_db()
        assert order.status == 'pending'

    def test_payment_failure_keeps_reservation_so_retry_cannot_oversell(self, client, jwt_client_factory):
        user = CustomUserFactory()
        product = ProductFactory(stock=1)
        created = jwt_client_factory(user).post(
            '/api/orders/orders/',
            {
                'items': [{'product_id': product.id, 'quantity': 1}],
                'payment_method': 'MPESA',
            },
            content_type='application/json',
        )
        assert created.status_code == 201
        order_id = created.json()['id']

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.return_value = {
                'ResponseCode': '0',
                'MerchantRequestID': 'MR-F2',
                'CheckoutRequestID': 'CR-F2',
            }
            payment = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order_id},
                content_type='application/json',
            )
        assert payment.status_code == 200

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'failed'
            failed = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CR-F2', result_code='1032'),
                content_type='application/json',
            )
        assert failed.status_code == 200

        product.refresh_from_db()
        assert product.reserved_stock == 1
        # A second order cannot reserve the same unit while the first order
        # can still retry and pay.
        second = jwt_client_factory(user).post(
            '/api/orders/orders/',
            {
                'items': [{'product_id': product.id, 'quantity': 1}],
                'payment_method': 'MPESA',
            },
            content_type='application/json',
        )
        assert second.status_code == 400

    def test_cannot_delete_order_with_payment_in_progress(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='pending')
        TransactionFactory(user=user, order=order, status='pending')

        response = jwt_client_factory(user).delete(
            f'/api/orders/orders/{order.id}/',
        )

        assert response.status_code == 400
        assert Order.objects.filter(id=order.id).exists()
