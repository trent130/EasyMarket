from decimal import Decimal
from unittest.mock import patch

import pytest

from payment.models import PaymentAuditLog
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    RefundFactory,
    TransactionFactory,
)

from .helpers import (
    _post_reversal,
    _reversal_payload,
)

pytestmark = pytest.mark.django_db


class TestStrandedPayments:
    """A charge the provider took for an order that can no longer be paid."""

    @staticmethod
    def _success_payload(checkout_request_id, amount, receipt):
        return {'Body': {'stkCallback': {
            'CheckoutRequestID': checkout_request_id,
            'ResultCode': '0',
            'CallbackMetadata': {'Item': [
                {'Name': 'Amount', 'Value': amount},
                {'Name': 'MpesaReceiptNumber', 'Value': receipt},
            ]},
        }}}

    def test_late_success_after_cancel_is_refundable(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA', status='pending')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R1-LATE',
            status='failed',
        )
        canceled = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/cancel/',
            {'reason': 'Changed my mind'},
            content_type='application/json',
        )
        assert canceled.status_code == 200

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload('R1-LATE', transaction.amount, 'R-LATE'),
                content_type='application/json',
            )
        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.mpesa_receipt == 'R-LATE'
        assert transaction.refund_required is True
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_required'
        ).exists()
        assert order.status == 'canceled'
        assert order.payment_status is False

        admin = CustomUserFactory(is_staff=True)
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-R1',
            }
            refund = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Late payment after cancellation'},
                content_type='application/json',
            )
        assert refund.status_code == 202
        assert mpesa_client.return_value.process_refund.call_args.kwargs[
            'transaction_id'
        ] == 'R-LATE'

        callback = _post_reversal(
            client, _reversal_payload('CONV-R1', 'R-LATE')
        )
        assert callback.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        # The order was already closed and unpaid: reversing the late charge
        # must not mark it as paid or refunded.
        assert order.status == 'canceled'
        assert order.payment_status is False

    def test_late_success_after_order_delete_is_refundable(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R1-DELETED',
            status='failed',
        )
        order.delete()
        transaction.refresh_from_db()
        assert transaction.order_id is None

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload('R1-DELETED', transaction.amount, 'R-DEL'),
                content_type='application/json',
            )
        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == 'R-DEL'
        assert transaction.refund_required is True

        admin = CustomUserFactory(is_staff=True)
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-DEL',
            }
            refund = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Payment for a deleted order'},
                content_type='application/json',
            )
        assert refund.status_code == 202

    def test_partial_refunds_are_cumulative(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='completed',
            amount=Decimal('100.00'),
            mpesa_receipt='R-CUM',
        )
        url = f'/api/payment/transactions/{transaction.transaction_id}/refund/'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-P1',
            }
            first = jwt_client_factory(admin).post(
                url,
                {'amount': '10.00', 'reason': 'Partial damage'},
                content_type='application/json',
            )
        assert first.status_code == 202
        _post_reversal(client, _reversal_payload('CONV-P1', 'R-CUM'))
        transaction.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.refunded_amount == Decimal('10.00')
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='partial_refund_confirmed'
        )
        assert audit.details['refunded_total'] == '10.00'

        # 95.00 is more than the 90.00 that is still refundable.
        with patch('payment.views.MpesaClient') as mpesa_client:
            over = jwt_client_factory(admin).post(
                url,
                {'amount': '95.00', 'reason': 'Partial damage'},
                content_type='application/json',
            )
        assert over.status_code == 400
        mpesa_client.assert_not_called()

        # Omitting the amount defaults to what is still refundable.
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-P2',
            }
            second = jwt_client_factory(admin).post(
                url,
                {'reason': 'Rest of the money'},
                content_type='application/json',
            )
        assert second.status_code == 202
        assert mpesa_client.return_value.process_refund.call_args.kwargs[
            'amount'
        ] == Decimal('90.00')

        _post_reversal(client, _reversal_payload('CONV-P2', 'R-CUM'))
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        assert transaction.refunded_amount == Decimal('100.00')
        assert order.status == 'refunded'

    def test_duplicate_payment_is_marked_refundable(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(
            user=user, payment_method='MPESA', payment_status=True
        )
        TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            status='completed',
            mpesa_receipt='R-FIRST',
        )
        duplicate = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R5-DUP',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload('R5-DUP', duplicate.amount, 'R-DUP'),
                content_type='application/json',
            )
        assert response.status_code == 200
        duplicate.refresh_from_db()
        order.refresh_from_db()
        assert duplicate.status == 'failed'
        assert duplicate.refund_required is True
        assert duplicate.mpesa_receipt == 'R-DUP'

        admin = CustomUserFactory(is_staff=True)
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-DUP',
            }
            refund = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{duplicate.transaction_id}/refund/',
                {'reason': 'Duplicate charge'},
                content_type='application/json',
            )
        assert refund.status_code == 202

        _post_reversal(client, _reversal_payload('CONV-DUP', 'R-DUP'))
        duplicate.refresh_from_db()
        order.refresh_from_db()
        assert duplicate.status == 'refunded'
        # The first charge still pays the order.
        assert order.payment_status is True
        assert order.status == 'pending'

    def test_unverifiable_late_success_keeps_only_audit_evidence(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R2-UNVERIFIED',
            status='failed',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.side_effect = Exception('down')
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload(
                    'R2-UNVERIFIED', transaction.amount, 'R-UNVERIFIED'
                ),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        # Not applied without provider confirmation, and the unauthenticated
        # receipt is never persisted on the transaction.
        assert transaction.status == 'failed'
        assert transaction.mpesa_receipt == ''
        assert order.payment_status is False
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='unverified_success'
        )
        assert audit.details['raw_body']['CheckoutRequestID'] == 'R2-UNVERIFIED'
        assert audit.details['mpesa_receipt'] == 'R-UNVERIFIED'

    def test_unconfirmed_success_is_retried_by_the_maintenance_command(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-RETRY-UNVERIFIED',
            status='failed',
            mpesa_receipt='R-RETRY',
        )
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=order,
            action='unverified_success',
            details={},
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': None,
            }
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True

    def test_unconfirmed_success_retry_stores_the_provider_receipt(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-RETRY-PROVIDER',
            status='failed',
        )
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=order,
            action='unverified_success',
            details={'mpesa_receipt': 'ATTACKER-RECEIPT'},
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'completed', 'receipt': 'R-PROVIDER',
            }
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == 'R-PROVIDER'
        assert order.payment_status is True

    def test_confirmed_failure_closes_the_unverified_success_retry(self):
        from django.core.management import call_command

        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='CR-RETRY-CLOSED',
            status='failed',
        )
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=order,
            action='unverified_success',
            details={},
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {
                'status': 'failed', 'receipt': None,
            }
            call_command('expire_stale_payments')
        with patch('payment.views.MpesaClient') as mpesa_client:
            call_command('expire_stale_payments')

        transaction.refresh_from_db()
        assert transaction.status == 'failed'
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='unverified_success_closed'
        ).exists()
        # The definitive answer closes the retry: no further provider call.
        mpesa_client.assert_not_called()

    def test_success_callback_with_a_missing_order_is_recorded(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R-MISSING',
        )
        order.delete()
        transaction.refresh_from_db()
        assert transaction.order_id is None

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload('R-MISSING', transaction.amount, 'R-GONE'),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.mpesa_receipt == 'R-GONE'
        assert transaction.refund_required is True
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_required'
        ).exists()

    def test_success_callback_for_a_closed_order_keeps_the_receipt(self, client):
        user = CustomUserFactory()
        order = OrderFactory(
            user=user, payment_method='MPESA', status='canceled'
        )
        transaction = TransactionFactory(
            user=user,
            order=order,
            amount=order.total_amount,
            checkout_request_id='R-CLOSED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._success_payload(
                    'R-CLOSED', transaction.amount, 'R-CLOSED-RECEIPT'
                ),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert transaction.mpesa_receipt == 'R-CLOSED-RECEIPT'
        assert transaction.refund_required is True
        assert order.payment_status is False
