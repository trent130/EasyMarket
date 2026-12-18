from decimal import Decimal
from unittest.mock import patch

import pytest

from payment.models import PaymentAuditLog, Transaction
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    TransactionFactory,
)

from .helpers import _callback_payload

pytestmark = pytest.mark.django_db


class TestStkCallbackReceipts:
    """Receipts from replayed or late success callbacks are verified before storage."""

    def test_two_attempts_cannot_both_complete(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        first = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='M1-FIRST',
        )
        second = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='M1-SECOND',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M1-FIRST', amount=first.amount),
                content_type='application/json',
            )
            client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M1-SECOND', amount=second.amount),
                content_type='application/json',
            )

        first.refresh_from_db()
        second.refresh_from_db()
        order.refresh_from_db()
        assert first.status == 'completed'
        assert second.status != 'completed'
        assert Transaction.objects.filter(
            order=order, status='completed'
        ).count() == 1
        assert order.payment_status is True
        assert PaymentAuditLog.objects.filter(
            transaction=second, action='duplicate_payment'
        ).exists()

    def test_receipt_is_recovered_when_verification_completed_first(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='M2-RACE',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            verify = jwt_client_factory(user).post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
            )
        assert verify.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == ''

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': None,
            }
            callback = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M2-RACE', amount=transaction.amount),
                content_type='application/json',
            )

        assert callback.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == 'RECEIPT-1'

    def test_replayed_success_callback_does_not_overwrite_a_stored_receipt(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='M3-WRONG-RECEIPT',
            status='completed',
            mpesa_receipt='REAL-RECEIPT',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': None,
            }
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M3-WRONG-RECEIPT', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        # A callback body is unauthenticated: it never replaces a receipt.
        assert transaction.mpesa_receipt == 'REAL-RECEIPT'
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='receipt_mismatch'
        )
        assert audit.details['reason'] == 'existing_receipt'
        assert audit.details['previous_receipt'] == 'REAL-RECEIPT'
        assert audit.details['mpesa_receipt'] == 'RECEIPT-1'
        assert audit.details['raw_body']['CheckoutRequestID'] == 'M3-WRONG-RECEIPT'

    def test_first_success_callback_does_not_store_a_receipt_daraja_contradicts(
        self, client
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='M4-PROVIDER-DIFF',
        )
        payload = {'Body': {'stkCallback': {
            'CheckoutRequestID': 'M4-PROVIDER-DIFF',
            'ResultCode': '0',
            'CallbackMetadata': {'Item': [
                {'Name': 'Amount', 'Value': transaction.amount},
                {'Name': 'MpesaReceiptNumber', 'Value': 'FORGED-R'},
            ]},
        }}}

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed',
                'receipt': 'PROVIDER-REAL',
            }
            response = client.post(
                '/api/payment/mpesa-callback/',
                payload,
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        # The body receipt is never stored when Daraja reports another one.
        assert transaction.mpesa_receipt == 'PROVIDER-REAL'
        assert order.payment_status is True
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='receipt_mismatch'
        )
        assert audit.details['mpesa_receipt'] == 'FORGED-R'
        assert audit.details['provider_receipt'] == 'PROVIDER-REAL'

    def test_oversized_callback_values_are_bounded_in_audit_rows(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=Decimal('100.00'),
            checkout_request_id='M4-OVERSIZED',
        )
        payload = {'Body': {'stkCallback': {
            'CheckoutRequestID': 'M4-OVERSIZED',
            'ResultCode': '0',
            'CallbackMetadata': {'Item': [
                {'Name': 'Amount', 'Value': Decimal('50.00')},
                {'Name': 'MpesaReceiptNumber', 'Value': 'R' * 50_000},
            ]},
        }}}

        response = client.post(
            '/api/payment/mpesa-callback/',
            payload,
            content_type='application/json',
        )

        assert response.status_code == 200
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='amount_mismatch'
        )
        assert len(audit.details['mpesa_receipt']) <= 50
        # The raw body is capped too: no 50 KB values in the audit trail.
        assert len(str(audit.details['raw_body'])) < 5000

    def test_provider_receipt_mismatch_is_not_stored(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='M3-PROVIDER-MISMATCH',
            status='completed',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            # Daraja's own record disagrees with the callback body.
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': 'PROVIDER-RECEIPT',
            }
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload(
                    'M3-PROVIDER-MISMATCH', amount=transaction.amount
                ),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == ''
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='receipt_mismatch'
        )
        assert audit.details['reason'] == 'provider_receipt_mismatch'
        assert audit.details['provider_receipt'] == 'PROVIDER-RECEIPT'

    def test_matching_provider_receipt_is_stored(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='M3-PROVIDER-MATCH',
            status='completed',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': 'RECEIPT-1',
            }
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload(
                    'M3-PROVIDER-MATCH', amount=transaction.amount
                ),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == 'RECEIPT-1'
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='receipt_stored'
        )
        assert audit.details['provider_receipt'] == 'RECEIPT-1'

    def test_replayed_success_callback_does_not_store_an_unverified_receipt(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='M3-UNVERIFIED',
            status='completed',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.side_effect = Exception('down')
            response = client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M3-UNVERIFIED', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == ''
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='receipt_stored'
        ).exists()

    def test_late_success_reconciles_an_earlier_failure(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='M2-LATE',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'failed'
            client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M2-LATE', result_code='1032'),
                content_type='application/json',
            )
        transaction.refresh_from_db()
        assert transaction.status == 'failed'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            client.post(
                '/api/payment/mpesa-callback/',
                _callback_payload('M2-LATE', amount=transaction.amount),
                content_type='application/json',
            )

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == 'RECEIPT-1'
        assert order.payment_status is True
