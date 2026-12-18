from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import override_settings

from payment.models import PaymentAuditLog, Transaction
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    TransactionFactory,
)

from .helpers import _callback_payload

pytestmark = pytest.mark.django_db


class TestStkCallbacks:
    """The unauthenticated STK result callback validates every state change."""

    def test_mpesa_callback_completes_transaction_and_order_for_string_result_code(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
            checkout_request_id='CALLBACK-1',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-1', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == 'RECEIPT-1'
        assert order.payment_status is True
        assert order.payment_date is not None

    def test_mpesa_callback_is_unauthenticated(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-OPEN',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-OPEN', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    @override_settings(MPESA_CALLBACK_IP_ALLOWLIST=['10.0.0.1'])
    def test_mpesa_callback_rejects_ip_outside_allowlist(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-IP',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-IP', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 403
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    @override_settings(MPESA_CALLBACK_IP_ALLOWLIST=['127.0.0.1'])
    def test_mpesa_callback_accepts_allowlisted_ip(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-IP-OK',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-IP-OK', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_mpesa_callback_unknown_checkout_id_is_acknowledged(self, client):
        response = client.post(
            '/api/payment/mpesa-callback/',
            _callback_payload('UNKNOWN-1', amount=100),
            content_type='application/json',
        )
        assert response.status_code == 200
        assert Transaction.objects.filter(
            checkout_request_id='UNKNOWN-1'
        ).exists() is False

    def test_mpesa_callback_without_checkout_request_id_is_rejected(self, client):
        response = client.post(
            '/api/payment/mpesa-callback/',
            {'Body': {'stkCallback': {'ResultCode': 0, 'ResultDesc': 'Success'}}},
            content_type='application/json',
        )

        assert response.status_code == 400

    def test_mpesa_callback_ignores_a_refunded_transaction(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CALLBACK-REFUNDED',
            status='refunded',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-REFUNDED', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        # A refunded charge must never be completed again (or re-receipted).
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'refunded'
        order.refresh_from_db()
        assert order.payment_status is False

    def test_c2b_confirmation_is_acknowledged_without_creating_transactions(self, client):
        before = Transaction.objects.count()
        response = client.post(
            '/api/payment/mpesa-callback/',
            {'TransID': 'C2B-123', 'TransAmount': '250.00', 'BillRefNumber': 'Order-1'},
            content_type='application/json',
        )

        assert response.status_code == 200
        assert Transaction.objects.count() == before

    @override_settings(MPESA_CALLBACK_IP_ALLOWLIST=['10.0.0.1'])
    def test_validation_and_reversal_callbacks_reject_untrusted_ip(self, client):
        validation = client.post(
            '/api/payment/webhooks/mpesa/validation/',
            {'TransID': 'TXN-1', 'TransAmount': '100.00'},
            content_type='application/json',
        )
        reversal = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {'ResultCode': 0, 'TransactionID': 'TXN-1'}},
            content_type='application/json',
        )

        assert validation.status_code == 403
        assert reversal.status_code == 403

    def test_mpesa_callback_rejects_amount_mismatch(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=Decimal('100.00'),
            checkout_request_id='CALLBACK-AMOUNT',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-AMOUNT', amount=Decimal('50.00')),
                content_type='application/json',
            )

        assert response.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False
        # The mismatch is not applied, but it is kept for reconciliation.
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='amount_mismatch'
        )
        assert audit.details['expected_amount'] == '100.00'
        assert audit.details['callback_amount'] == '50.00'
        assert audit.details['mpesa_receipt'] == 'RECEIPT-1'
        assert audit.details['raw_body']['CheckoutRequestID'] == 'CALLBACK-AMOUNT'

    def test_mpesa_callback_requires_provider_confirmation(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-NOT-CONFIRMED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'failed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload(
                    'CALLBACK-NOT-CONFIRMED', amount=transaction.amount
                ),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_mpesa_callback_provider_error_does_not_complete(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-ERROR',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.side_effect = Exception('down')
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-ERROR', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 502
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_mpesa_callback_replay_is_idempotent(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-REPLAY',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            payload = _callback_payload(
                'CALLBACK-REPLAY', amount=transaction.amount
            )
            first = client.post(
                '/api/payment/mpesa-callback/',
                payload,
                content_type='application/json',
            )
            order.refresh_from_db()
            first_payment_date = order.payment_date
            first_updated_at = order.updated_at
            second = client.post(
                '/api/payment/mpesa-callback/',
                payload,
                content_type='application/json',
            )

        assert first.status_code == 200
        assert second.status_code == 200
        # The replay must not call the provider again nor touch the order.
        assert mpesa_client.return_value.query_payment_status.call_count == 1
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_date == first_payment_date
        assert order.updated_at == first_updated_at

    def test_mpesa_callback_failure_does_not_complete_later(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-FAILED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'failed'
            failed = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-FAILED', result_code='1032'),
                content_type='application/json',
            )
        with patch('payment.views.MpesaClient') as mpesa_client:
            replay = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-FAILED', amount=transaction.amount),
                content_type='application/json',
            )

        assert failed.status_code == 200
        assert replay.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'failed'
        assert order.payment_status is False

    def test_forged_failure_callback_is_verified_with_the_provider(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-FORGED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-FORGED', result_code='1032'),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        # The provider says the money was taken: do not fail the attempt.
        assert transaction.status == 'completed'
        assert order.payment_status is True

    def test_unverifiable_failure_callback_leaves_payment_pending(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-UNVERIFIED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.side_effect = Exception('down')
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-UNVERIFIED', result_code='1032'),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'pending'

    def test_canceled_order_is_not_completed_by_a_callback(self, client):
        user = CustomUserFactory()
        order = OrderFactory(
            user=user, payment_method='MPESA', status='canceled'
        )
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-CANCELED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('CALLBACK-CANCELED', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_malformed_callback_bodies_do_not_crash(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-MALFORMED',
        )

        payloads = [
            {'Body': 'nonsense'},
            {'Body': {'stkCallback': 'nonsense'}},
            {'Body': [1, 2, 3]},
            {
                'Body': {'stkCallback': {
                    'CheckoutRequestID': 'CALLBACK-MALFORMED',
                    'ResultCode': '0',
                    'CallbackMetadata': {'Item': ['nonsense']},
                }}
            },
        ]
        for payload in payloads:
            response = client.post(
                '/api/payment/mpesa-callback/',
                payload,
                content_type='application/json',
            )
            assert response.status_code in (200, 400)

        transaction.refresh_from_db()
        assert transaction.status == 'pending'
