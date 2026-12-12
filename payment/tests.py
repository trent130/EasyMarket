import pytest
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone
from payment.models import PaymentAuditLog, Transaction
from payment import utils as payment_utils
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    RefundFactory,
    TransactionFactory,
)


pytestmark = pytest.mark.django_db


def test_validate_phone_number_invalid_country():
    valid, _ = payment_utils.validate_phone_number("+15551234567")
    assert valid is False


def test_validate_phone_number_wrong_length():
    valid, _ = payment_utils.validate_phone_number("+25470000000")
    assert valid is False


def test_validate_payment_amount_invalid_method():
    valid, msg = payment_utils.validate_payment_amount(Decimal("100.00"), "BITCOIN")
    assert valid is False
    assert "Invalid" in msg


def test_format_currency_default():
    result = payment_utils.format_currency(Decimal("0"))
    assert "0.00" in result


def test_generate_transaction_id_contains_txn():
    txn_id = payment_utils.generate_transaction_id()
    assert "TXN" in txn_id


class TestTransactionModel:
    def test_str(self):
        txn = TransactionFactory()
        assert str(txn) == f"{txn.reference} - {txn.amount}"

    def test_pending_default(self):
        txn = TransactionFactory()
        assert txn.status == 'pending'

    def test_unique_transaction_id(self):
        TransactionFactory(transaction_id="UNIQUE001")
        with pytest.raises(Exception):
            TransactionFactory(transaction_id="UNIQUE001")

    def test_reference_is_not_unique_so_an_order_can_retry(self):
        # A retry for the same order reuses the Order-<id> reference.
        TransactionFactory(reference="REF001")
        second = TransactionFactory(reference="REF001")
        assert second.reference == "REF001"

    def test_unique_checkout_request_id(self):
        TransactionFactory(checkout_request_id="CR001")
        with pytest.raises(Exception):
            TransactionFactory(checkout_request_id="CR001")

    def test_negative_amount_rejected(self):
        user = CustomUserFactory()
        txn = TransactionFactory.build(amount=Decimal("-100.00"), user=user)
        with pytest.raises(ValidationError) as exc:
            txn.full_clean()
        assert 'amount' in exc.value.error_dict

    def test_zero_amount_rejected(self):
        user = CustomUserFactory()
        txn = TransactionFactory.build(amount=Decimal("0.00"), user=user)
        with pytest.raises(ValidationError) as exc:
            txn.full_clean()
        assert 'amount' in exc.value.error_dict


class TestPaymentUtils:
    def test_generate_transaction_id_format(self):
        txn_id = payment_utils.generate_transaction_id()
        assert txn_id.startswith("TXN")
        assert len(txn_id) > 10

    def test_validate_phone_number_valid(self):
        valid, cleaned = payment_utils.validate_phone_number("+254700000000")
        assert valid is True
        assert cleaned == "254700000000"

    def test_validate_phone_number_invalid(self):
        valid, _ = payment_utils.validate_phone_number("123")
        assert valid is False

    def test_validate_payment_amount_mpesa_valid(self):
        valid, _ = payment_utils.validate_payment_amount(Decimal("100.00"), "mpesa")
        assert valid is True

    def test_format_currency(self):
        result = payment_utils.format_currency(Decimal("1234.50"))
        assert "1,234.50" in result
        assert "KES" in result

    def test_calculate_transaction_fee_default(self):
        fee = payment_utils.calculate_transaction_fee(Decimal("1000.00"), "CASH")
        assert fee == Decimal("0.00")


class TestMpesaClient:
    def test_stk_push_sends_the_amount_as_a_decimal_string(self):
        from payment.mpesa import MpesaClient

        client = MpesaClient.__new__(MpesaClient)
        client.business_shortcode = '174379'
        client.passkey = 'passkey'
        client.access_token = 'token'
        client.stk_push_url = 'https://example.invalid/stkpush'

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {'ResponseCode': '0'}
            client.stk_push(
                phone_number='254700000000',
                amount=Decimal('100.50'),
                account_reference='Order-1',
                transaction_desc='Payment',
            )

        assert post.call_args.kwargs['json']['Amount'] == '100.50'


class TestPaymentAPI:
    def test_list_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/")
        assert resp.status_code == 401

    def test_list_authenticated(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/payment/transactions/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_history_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/history/")
        assert resp.status_code == 401

    def test_history_authenticated(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/payment/transactions/history/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_receipt_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/1/receipt/")
        assert resp.status_code == 401

    def test_verify_payment_validation(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/payment/verify/",
            {},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_refund_nonexistent_transaction(self, client):
        admin = CustomUserFactory(is_staff=True)
        response = client.post(
            "/api/payment/transactions/does-not-exist/refund/",
            {"reason": "Defective"},
            content_type="application/json",
            **self._auth_headers(admin),
        )
        assert response.status_code == 404

    def test_refund_requires_admin(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=user, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 403
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_refund_requires_an_approved_refund_record(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='pending')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
                **self._auth_headers(admin),
            )

        assert response.status_code == 400
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_refund_uses_url_transaction_without_body_transaction_id(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'refund_id': 'REFUND-1',
            }
            response = client.post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
                **self._auth_headers(admin),
            )

        assert response.status_code == 200
        assert response.data['refund_id'] == 'REFUND-1'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        assert order.status == 'refunded'
        audit = PaymentAuditLog.objects.get(transaction=transaction)
        assert audit.action == 'refund_processed'
        assert audit.actor == admin
        assert audit.details['refund_id'] == 'REFUND-1'

    def test_refund_provider_failure_keeps_state(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin, order=order, status='completed'
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': False,
                'message': 'Reversal rejected',
            }
            response = client.post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Defective item'},
                content_type='application/json',
                **self._auth_headers(admin),
            )

        assert response.status_code == 400
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.status == 'pending'
        assert not PaymentAuditLog.objects.filter(transaction=transaction).exists()

    def test_receipt_exposes_the_serializer_contract(self, client):
        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='completed')

        response = client.get(
            f'/api/payment/transactions/{transaction.transaction_id}/receipt/',
            **self._auth_headers(user),
        )

        assert response.status_code == 200
        assert response.data['transaction_id'] == transaction.transaction_id
        assert response.data['status'] == 'completed'
        assert response.data['customer_name'] == user.full_name
        assert response.data['payment_method_details']['type'] == 'M-Pesa'

    def _auth_headers(self, user):
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        return {'HTTP_AUTHORIZATION': f'Bearer {token}'}

    def test_mpesa_initiation_rejects_another_users_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=CustomUserFactory(), payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 400
        mpesa_client.assert_not_called()

    def test_mpesa_initiation_returns_canonical_pending_response(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.return_value = {
                'ResponseCode': '0',
                'MerchantRequestID': 'MR-1',
                'CheckoutRequestID': 'CR-1',
            }
            response = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 200
        assert set(response.data) == {
            'message', 'transaction_id', 'checkout_request_id', 'status'
        }
        assert response.data['message'] == 'Payment initiated'
        assert isinstance(response.data['transaction_id'], str)
        assert response.data['checkout_request_id'] == 'CR-1'
        assert response.data['status'] == 'pending'

    def test_payment_verification_rejects_another_users_transaction(self, client):
        owner = CustomUserFactory()
        attacker = CustomUserFactory()
        order = OrderFactory(user=owner, payment_method='MPESA')
        transaction = TransactionFactory(
            user=owner,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
                **self._auth_headers(attacker),
            )

        assert response.status_code == 404
        mpesa_client.assert_not_called()

    def test_payment_verification_pending_is_lowercase(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'PENDING'
            response = client.post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 200
        assert response.data['status'] == 'pending'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_stale_pending_payment_asks_the_provider_before_failing(self, client):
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
            response = client.post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 200
        assert response.data['status'] == 'completed'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True

    def test_stale_pending_payment_stays_pending_when_provider_is_unreachable(self, client):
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
            response = client.post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 502
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def _callback_payload(self, checkout_request_id, amount=None, result_code='0'):
        stk_callback = {
            'CheckoutRequestID': checkout_request_id,
            'ResultCode': result_code,
        }
        if amount is not None:
            stk_callback['CallbackMetadata'] = {
                'Item': [
                    {'Name': 'Amount', 'Value': amount},
                    {'Name': 'MpesaReceiptNumber', 'Value': 'RECEIPT-1'},
                ]
            }
        return {'Body': {'stkCallback': stk_callback}}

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
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('CALLBACK-1', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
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
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('CALLBACK-OPEN', amount=transaction.amount),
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
                self._callback_payload('CALLBACK-IP', amount=transaction.amount),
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
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('CALLBACK-IP-OK', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

    def test_mpesa_callback_unknown_checkout_id_is_acknowledged(self, client):
        response = client.post(
            '/api/payment/mpesa-callback/',
            self._callback_payload('UNKNOWN-1', amount=100),
            content_type='application/json',
        )
        assert response.status_code == 200
        assert Transaction.objects.filter(
            checkout_request_id='UNKNOWN-1'
        ).exists() is False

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
                self._callback_payload('CALLBACK-AMOUNT', amount=Decimal('50.00')),
                content_type='application/json',
            )

        assert response.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_mpesa_callback_requires_provider_confirmation(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
            checkout_request_id='CALLBACK-NOT-CONFIRMED',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'failed'
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload(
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
                self._callback_payload('CALLBACK-ERROR', amount=transaction.amount),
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
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            payload = self._callback_payload(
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
        assert mpesa_client.return_value.check_payment_status.call_count == 1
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

        failed = client.post(
            '/api/payment/mpesa-callback/',
            self._callback_payload('CALLBACK-FAILED', result_code='1032'),
            content_type='application/json',
        )
        with patch('payment.views.MpesaClient') as mpesa_client:
            replay = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('CALLBACK-FAILED', amount=transaction.amount),
                content_type='application/json',
            )

        assert failed.status_code == 200
        assert replay.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'failed'
        assert order.payment_status is False

    def test_mpesa_validation_and_reversal_callbacks_acknowledge_without_state_change(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user, order=order, amount=order.total_amount,
        )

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

        assert validation.status_code == 200
        assert validation.data['ResultCode'] == 0
        assert reversal.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'pending'
        assert order.payment_status is False

    def test_payment_verification_completion_updates_order_atomically(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')
        transaction = TransactionFactory(
            user=user,
            amount=order.total_amount,
            reference=f'Order-{order.id}',
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'COMPLETED'
            response = client.post(
                '/api/payment/verify/',
                {
                    'transaction_id': transaction.transaction_id,
                    'order_id': order.id,
                },
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 200
        assert response.data['status'] == 'completed'
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True
        assert order.payment_date is not None

    def test_transaction_evidence_cannot_be_modified_or_deleted(self, client):
        user = CustomUserFactory()
        transaction = TransactionFactory(user=user)
        original = {
            'amount': transaction.amount,
            'status': transaction.status,
            'payment_method': transaction.payment_method,
            'phone_number': transaction.phone_number,
            'reference': transaction.reference,
            'checkout_request_id': transaction.checkout_request_id,
            'description': transaction.description,
        }
        url = f'/api/payment/transactions/{transaction.transaction_id}/'

        patch_response = client.patch(
            url,
            {
                'amount': '999.99',
                'status': 'completed',
                'payment_method': 'CASH',
                'phone_number': '254711111111',
                'reference': 'changed-reference',
                'checkout_request_id': 'changed-checkout',
                'description': 'changed-description',
            },
            content_type='application/json',
            **self._auth_headers(user),
        )
        delete_response = client.delete(
            url, **self._auth_headers(user)
        )

        assert patch_response.status_code == 405
        assert delete_response.status_code == 405
        transaction.refresh_from_db()
        for field, value in original.items():
            assert getattr(transaction, field) == value

    def test_second_payment_attempt_for_the_same_order_is_allowed(self, client):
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
            first = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )
            second = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert first.status_code == 200
        assert second.status_code == 200
        attempts = Transaction.objects.filter(order=order).order_by('timestamp')
        assert attempts.count() == 2
        assert {
            attempt.checkout_request_id for attempt in attempts
        } == {'CR-RETRY-1', 'CR-RETRY-2'}

    def test_transaction_is_created_before_stk_push_and_amount_is_a_string(self, client):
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
            response = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 200
        assert observed == {
            'transaction_exists': True,
            'amount': '100.00',
        }

    def test_failed_stk_push_is_recorded(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_method='MPESA')

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.stk_push.side_effect = Exception('provider down')
            response = client.post(
                '/api/payment/mpesa/',
                {'phone_number': '254700000000', 'order_id': order.id},
                content_type='application/json',
                **self._auth_headers(user),
            )

        assert response.status_code == 500
        attempt = Transaction.objects.get(order=order)
        assert attempt.status == 'failed'
        assert attempt.checkout_request_id is None
