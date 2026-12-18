from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from orders.models import Order
from payment.models import Transaction
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestCheckoutAPI:
    """STK push initiation and the payment verification endpoint."""

    def test_verify_payment_reconciles_a_failed_transaction(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='VERIFY-FAILED',
            status='failed',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 200
        assert response.data['status'] == 'completed'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True

    def test_verify_payment_validation(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        resp = client.post(
            "/api/payment/verify/",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_mpesa_initiation_rejects_another_users_order(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=CustomUserFactory(), payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert response.status_code == 400
        mpesa_client.assert_not_called()

    def test_mpesa_initiation_returns_canonical_pending_response(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.return_value = {
                'ResponseCode': '0',
                'MerchantRequestID': 'MR-1',
                'CheckoutRequestID': 'CR-1',
            }
            response = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert response.status_code == 200
        assert set(response.data) == {
            'message', 'transaction_id', 'checkout_request_id', 'status'
        }
        assert response.data['message'] == 'Payment initiated'
        assert isinstance(response.data['transaction_id'], str)
        assert response.data['checkout_request_id'] == 'CR-1'
        assert response.data['status'] == 'pending'

    def test_payment_verification_rejects_another_users_transaction(self, client, jwt_client_factory):
        owner = CustomUserFactory()
        attacker = CustomUserFactory()
        order = OrderFactory(user=owner, payment_method='MPESA')
        transaction = TransactionFactory(
            user=owner,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = jwt_client_factory(attacker).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 404
        mpesa_client.assert_not_called()

    def test_payment_verification_pending_is_lowercase(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'PENDING'
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 200
        assert response.data['status'] == 'pending'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_unknown_provider_code_does_not_fail_the_payment(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='UNKNOWN-CODE',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'unknown'
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 200
        assert response.data['status'] == 'pending'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_stale_pending_payment_asks_the_provider_before_failing(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='STALE-COMPLETED',
        )
        Transaction.objects.filter(pk=transaction.pk).update(
            timestamp=timezone.now() - timedelta(seconds=200)
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 200
        assert response.data['status'] == 'completed'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True

    def test_stale_pending_payment_stays_pending_when_provider_is_unreachable(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='STALE-UNREACHABLE',
        )
        Transaction.objects.filter(pk=transaction.pk).update(
            timestamp=timezone.now() - timedelta(seconds=200)
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.side_effect = Exception('down')
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 502
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_payment_verification_completion_updates_order_atomically(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'COMPLETED'
            response = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )

        assert response.status_code == 200
        assert response.data['status'] == 'completed'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True
        assert order.payment_date is not None

    def test_cancel_between_lookup_and_attempt_creation_is_rejected(
        self, client, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            def cancel_before_create(*args, **kwargs):
                # Simulates a cancel that slipped in after the unlocked
                # lookup but before the attempt row was created.
                Order.objects.filter(pk=order.pk).update(status='canceled')
                return mpesa_client.return_value
            mpesa_client.side_effect = cancel_before_create
            response = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert response.status_code == 400
        mpesa_client.return_value.stk_push.assert_not_called()
        assert not Transaction.objects.filter(order=order).exists()

    def test_second_payment_attempt_for_the_same_order_is_allowed(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.side_effect = [
                {
                    'ResponseCode': '0',
                    'MerchantRequestID': 'MR-1',
                    'CheckoutRequestID': 'CR-RETRY-1',
                },
                {
                    'ResponseCode': '0',
                    'MerchantRequestID': 'MR-2',
                    'CheckoutRequestID': 'CR-RETRY-2',
                },
            ]
            first = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )
            second = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert first.status_code == 200
        assert second.status_code == 200
        attempts = Transaction.objects.filter(order=order).order_by('timestamp')
        assert attempts.count() == 2
        assert {
            attempt.checkout_request_id for attempt in attempts
        } == {'CR-RETRY-1', 'CR-RETRY-2'}

    def test_transaction_is_created_before_stk_push_and_amount_is_a_string(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(
            user=user, payment_method='MPESA', total_amount=Decimal('100.00')
        )
        observed = {}

        def fake_push(**kwargs):
            observed['transaction_exists'] = Transaction.objects.filter(
                order=order, status='pending'
            ).exists()
            observed['amount'] = kwargs['amount']
            return {
                'ResponseCode': '0',
                'MerchantRequestID': 'MR-ORDER',
                'CheckoutRequestID': 'CR-ORDER',
            }

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.side_effect = fake_push
            response = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert response.status_code == 200
        assert observed == {
            'transaction_exists': True,
            'amount': '100.00',
        }

    def test_failed_stk_push_is_recorded(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.side_effect = Exception('provider down')
            response = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
            )

        assert response.status_code == 500
        attempt = Transaction.objects.get(order=order)
        assert attempt.status == 'failed'
        assert attempt.checkout_request_id is None
