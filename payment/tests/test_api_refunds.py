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
)

pytestmark = pytest.mark.django_db


class TestRefundAPI:
    """The admin-only refund endpoint and its reversal lifecycle."""

    def test_refund_nonexistent_transaction(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        response = jwt_client_factory(admin).post(
            "/api/payment/transactions/does-not-exist/refund/",
            {"reason": "Defective"},
            content_type="application/json",
        )
        assert response.status_code == 404

    def test_refund_requires_admin(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=user, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = jwt_client_factory(user).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 403
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_refund_dotted_transaction_id_does_not_bypass_admin_gate(
        self, client, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='completed',
            transaction_id='qa.txn.dotted-0001',
            mpesa_receipt='R-DOTTED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-DOTTED',
                'refund_id': 'REF-DOTTED',
            }
            response = jwt_client_factory(user).post(
                '/api/payment/transactions/qa.txn.dotted-0001/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 404
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_refund_handler_rechecks_admin_role(self):
        from django.test import RequestFactory
        from rest_framework.exceptions import PermissionDenied

        from payment.views import PaymentViewSet

        user = CustomUserFactory()
        request = RequestFactory().post(
            '/api/payment/transactions/qa.txn.dotted-0001/refund/',
            {'reason': 'Defective item'},
            content_type='application/json',
        )
        request.user = user

        with pytest.raises(PermissionDenied):
            PaymentViewSet().refund(
                request, transaction_id='qa.txn.dotted-0001'
            )

    def test_refund_allows_role_admin_without_staff(self, client, jwt_client_factory):
        # user_type='admin' is the app-level admin role; is_staff is legacy.
        admin = CustomUserFactory(user_type='admin', is_staff=False)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='completed',
            mpesa_receipt='R-ROLE-ADMIN',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-ROLE-ADMIN',
            }
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 202
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'

    def test_refund_requires_two_factor_verification(self, client, jwt_client_factory):
        from rest_framework_simplejwt.tokens import AccessToken

        admin = CustomUserFactory(is_staff=True, user_type='student')
        admin.two_factor_enabled = True
        admin.save(update_fields=['two_factor_enabled'])
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed', mpesa_receipt='R-2FA'
        )
        url = f'/api/payment/transactions/{transaction.transaction_id}/refund/'

        with patch('payment.views.MpesaClient') as mpesa_client:
            denied = jwt_client_factory(admin).post(
                url, {'reason': 'Defective item'},
                content_type='application/json',
            )
        assert denied.status_code == 403
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

        from rest_framework.test import APIClient

        token = AccessToken.for_user(admin)
        token['2fa'] = True
        verified_client = APIClient()
        verified_client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-2FA',
            }
            allowed = verified_client.post(
                url, {'reason': 'Defective item'},
                content_type='application/json',
            )
        assert allowed.status_code == 202
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'

    def test_refund_requires_an_approved_refund_record(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='pending')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 400
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_refund_is_finalised_by_the_reversal_callback(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='completed',
            mpesa_receipt='MPESA-RECEIPT-1',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'refund_id': 'CONV-1',
                'conversation_id': 'CONV-1',
            }
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 202
        assert response.data['refund_id'] == 'CONV-1'
        # The internal UUID must never be sent as the M-Pesa transaction id.
        assert mpesa_client.return_value.process_refund.call_args.kwargs[
            'transaction_id'
        ] == 'MPESA-RECEIPT-1'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert transaction.reversal_conversation_id == 'CONV-1'
        assert order.status == 'pending'

        callback = _post_reversal(
            client,
            {'Result': {
                'ConversationID': 'CONV-1',
                'TransactionID': 'MPESA-RECEIPT-1',
                'ResultCode': 0,
            }},
        )

        assert callback.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        assert order.status == 'refunded'
        assert order.payment_status is False
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='refund_confirmed'
        )
        assert audit.details['conversation_id'] == 'CONV-1'

    def test_refund_rejected_by_provider_keeps_state(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed', mpesa_receipt='R-1'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': False,
                'message': 'Reversal rejected',
            }
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 400
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.status == 'pending'
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()

    def test_refund_requires_a_stored_mpesa_receipt(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed', mpesa_receipt=''
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
            )

        assert response.status_code == 400
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_concurrent_refund_is_claimed_once(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed', mpesa_receipt='R-1'
        )
        url = f'/api/payment/transactions/{transaction.transaction_id}/refund/'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-1',
            }
            first = jwt_client_factory(admin).post(
                url, {'reason': 'Defective'},
                content_type='application/json',
            )
            second = jwt_client_factory(admin).post(
                url, {'reason': 'Defective'},
                content_type='application/json',
            )

        assert first.status_code == 202
        assert second.status_code == 400
        assert mpesa_client.return_value.process_refund.call_count == 1

    def test_reversal_callback_with_bogus_transaction_id_changes_nothing(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-REAL',
            reversal_conversation_id='CONV-M3',
            refund_amount=Decimal('100.00'),
        )

        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-M3',
                'TransactionID': 'BOGUS',
                'ResultCode': 0,
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert order.status == 'pending'
        assert order.payment_status is True

    def test_ambiguous_reversal_error_does_not_allow_a_second_call(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed', mpesa_receipt='R-M4'
        )
        url = f'/api/payment/transactions/{transaction.transaction_id}/refund/'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.side_effect = Exception('timeout')
            first = jwt_client_factory(admin).post(
                url, {'reason': 'Defective'},
                content_type='application/json',
            )
            second = jwt_client_factory(admin).post(
                url, {'reason': 'Defective'},
                content_type='application/json',
            )

        assert first.status_code == 502
        assert second.status_code in (400, 409)
        assert mpesa_client.return_value.process_refund.call_count == 1
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'

    def test_partial_refund_does_not_finalise_the_transaction(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='completed',
            amount=Decimal('100.00'),
            mpesa_receipt='R-PART',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-PART',
            }
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'amount': '10.00', 'reason': 'Partial damage'},
                content_type='application/json',
            )
        assert response.status_code == 202

        callback = _post_reversal(
            client,
            {'Result': {
                'ConversationID': 'CONV-PART',
                'TransactionID': 'R-PART',
                'ResultCode': 0,
            }},
        )

        assert callback.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.status == 'pending'
        assert order.payment_status is True
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='partial_refund_confirmed'
        ).exists()
