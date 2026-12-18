from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from orders.models import Order
from payment.models import PaymentAuditLog, Transaction
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


def _make_stale(transaction, seconds=25 * 60 * 60):
    Transaction.objects.filter(pk=transaction.pk).update(
        timestamp=timezone.now() - timedelta(seconds=seconds)
    )

class TestExpireStalePayments:
    def test_unreachable_provider_expires_the_attempt_and_cancels_the_order(
        self, client, jwt_client_factory
    ):
        from django.core.management import call_command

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
                'MerchantRequestID': 'MR-STALE',
                'CheckoutRequestID': 'CR-STALE',
            }
            payment = jwt_client_factory(user).post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order_id},
                content_type='application/json',
            )
        assert payment.status_code == 200
        transaction = Transaction.objects.get(order_id=order_id)
        _make_stale(transaction)

        # The provider cannot be reached, but after the TTL the attempt is
        # expired anyway so the order can be canceled and its stock freed.
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.side_effect = Exception('down')
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        order = Order.objects.get(id=order_id)
        product.refresh_from_db()
        assert transaction.status == 'failed'
        assert order.status == 'canceled'
        assert product.reserved_stock == 0

    def test_provider_completed_is_reconciled_not_expired(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-STALE-OK',
        )
        _make_stale(transaction)

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True
        assert order.status == 'pending'

    def test_unknown_provider_code_is_not_expired(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-UNKNOWN-CODE',
        )
        _make_stale(transaction)

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'unknown'
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        assert transaction.status == 'pending'

    def test_fresh_attempt_is_left_alone(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-FRESH',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')

        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.status == 'pending'

    @override_settings(PAYMENT_ATTEMPT_TTL_SECONDS=60)
    def test_settings_ttl_is_honoured(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-SHORT-TTL',
        )
        _make_stale(transaction, seconds=120)

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'failed'
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        assert transaction.status == 'failed'

    def test_unconfirmed_success_retry_gives_up_after_the_ttl(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='failed')
        audit = PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )
        PaymentAuditLog.objects.filter(pk=audit.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')

        mpesa_client.assert_not_called()
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='unverified_success_expired'
        ).exists()

    def test_replayed_success_does_not_reset_the_retry_ttl(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='failed')
        old = PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )
        PaymentAuditLog.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        # A replay of the same success callback.
        PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')

        mpesa_client.assert_not_called()
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='unverified_success_expired'
        ).exists()

    def test_unconfirmed_success_retries_are_spaced_out(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='failed')
        PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'unknown', 'receipt': None,
            }
            call_command('expire_stale_payments')
        assert mpesa_client.return_value.query_payment_status.call_count == 1
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='unverified_success_retry'
        ).exists()

        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')
        mpesa_client.assert_not_called()

    @override_settings(PAYMENT_UNVERIFIED_RETRY_INTERVAL_SECONDS=0)
    def test_unconfirmed_success_retry_interval_is_configurable(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount, status='failed'
        )
        PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )
        PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success_retry', details={}
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': None,
            }
            call_command('expire_stale_payments')

        assert mpesa_client.return_value.query_payment_status.call_count == 1
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_completed_but_unapplied_success_closes_the_retry(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        # The order was already paid by another attempt: nothing can be applied.
        order = OrderFactory(
            user=user, payment_method='MPESA', payment_status=True
        )
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            status='failed',
        )
        PaymentAuditLog.objects.create(
            transaction=transaction, action='unverified_success', details={}
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': None,
            }
            call_command('expire_stale_payments')

        assert PaymentAuditLog.objects.filter(
            transaction=transaction,
            action='unverified_success_closed',
            details__reason='not_applied',
        ).exists()

        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')
        mpesa_client.assert_not_called()

    def test_cash_orders_are_not_canceled(self):
        from django.core.management import call_command

        order = OrderFactory(status='pending', payment_method='CASH')
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        call_command('expire_stale_payments')

        order.refresh_from_db()
        assert order.status == 'pending'

    def test_cancel_is_allowed_when_the_pending_attempt_is_stale(
        self, client, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='pending')
        transaction = TransactionFactory(user=user, order=order, status='pending')
        _make_stale(transaction)

        response = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/cancel/',
            {'reason': 'Changed my mind'},
            content_type='application/json',
        )

        assert response.status_code == 200
        order.refresh_from_db()
        transaction.refresh_from_db()
        assert order.status == 'canceled'
        assert transaction.status == 'failed'

    def test_admin_cancel_is_blocked_by_a_fresh_pending_attempt(
        self, client, jwt_client_factory
    ):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, status='pending')
        TransactionFactory(user=admin, order=order, status='pending')

        response = jwt_client_factory(admin).patch(
            f'/api/orders/orders/{order.id}/',
            {'status': 'canceled'},
            content_type='application/json',
        )

        assert response.status_code == 400
        order.refresh_from_db()
        assert order.status == 'pending'
