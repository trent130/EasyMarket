from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone
from rest_framework.settings import api_settings

from orders.models import Order
from payment import utils as payment_utils
from payment.models import PaymentAuditLog, Transaction
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
    RefundFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


def _set_throttle_rate(monkeypatch, scope, rate):
    """Lower one DRF throttle rate for this test.

    SimpleRateThrottle binds THROTTLE_RATES at import time, so the shared
    rates dict is patched in place (monkeypatch restores it afterwards)
    instead of replacing settings.REST_FRAMEWORK.
    """
    monkeypatch.setitem(api_settings.DEFAULT_THROTTLE_RATES, scope, rate)


def _post_reversal(client, payload, provider_status='reversed'):
    """Post a reversal callback with Daraja's status query mocked.

    The callback never settles a success from the body alone, so a test that
    expects a settlement must answer the provider query too.
    """
    with patch('payment.views.MpesaClient') as mpesa_client:
        mpesa_client.return_value.query_transaction_status.return_value = {
            'success': True,
            'status': provider_status,
            'message': 'accepted',
        }
        return client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            payload,
            content_type='application/json',
        )


@pytest.fixture(autouse=True)
def _clear_mpesa_token_cache():
    """Keep the OAuth token cache from leaking between tests."""
    from django.core.cache import cache

    from payment.config import CACHE_SETTINGS

    cache.delete(CACHE_SETTINGS['access_token_key'])
    yield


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
    @staticmethod
    def _client():
        from payment.mpesa import MpesaClient

        client = MpesaClient.__new__(MpesaClient)
        client.business_shortcode = '174379'
        client.consumer_key = 'key'
        client.consumer_secret = 'secret'
        client.passkey = 'passkey'
        client.access_token = 'token'
        client.access_token_url = 'https://example.invalid/token'
        client.stk_push_url = 'https://example.invalid/stkpush'
        client.query_url = 'https://example.invalid/query'
        return client

    def test_stk_push_sends_the_amount_as_a_decimal_string(self):
        client = self._client()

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

    def test_access_token_is_fetched_with_basic_auth(self):
        client = self._client()

        with patch('payment.mpesa.requests.get') as get:
            get.return_value.raise_for_status.return_value = None
            get.return_value.json.return_value = {'access_token': 'fresh-token'}
            token = client._get_access_token()

        assert token == 'fresh-token'
        assert get.call_args.args[0] == client.access_token_url
        assert get.call_args.kwargs['auth'].username == 'key'
        assert get.call_args.kwargs['timeout'] == 30

    def test_access_token_is_reused_from_the_cache(self):
        client = self._client()

        with patch('payment.mpesa.requests.get') as get:
            get.return_value.raise_for_status.return_value = None
            get.return_value.json.return_value = {'access_token': 'cached-token'}
            assert client._get_access_token() == 'cached-token'
            assert client._get_access_token() == 'cached-token'

        assert get.call_count == 1

    def test_access_token_falls_back_when_the_cache_is_unavailable(self):
        client = self._client()

        with (
            patch('payment.mpesa.cache.get', side_effect=Exception('redis down')),
            patch('payment.mpesa.cache.set', side_effect=Exception('redis down')),
            patch('payment.mpesa.requests.get') as get,
        ):
            get.return_value.raise_for_status.return_value = None
            get.return_value.json.return_value = {'access_token': 'fresh-token'}
            assert client._get_access_token() == 'fresh-token'

        assert get.call_count == 1

    def test_access_token_request_error_propagates(self):
        import requests

        client = self._client()

        with patch('payment.mpesa.requests.get') as get:
            get.return_value.raise_for_status.side_effect = requests.exceptions.HTTPError('boom')
            with pytest.raises(requests.exceptions.HTTPError):
                client._get_access_token()

    def test_generate_password_encodes_shortcode_passkey_and_timestamp(self):
        import base64

        client = self._client()
        password, timestamp = client._generate_password()

        decoded = base64.b64decode(password).decode('ascii')
        assert decoded == f'174379passkey{timestamp}'
        assert len(timestamp) == 14 and timestamp.isdigit()

    def test_stk_push_payload_uses_the_routed_callback(self):
        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {'ResponseCode': '0'}
            client.stk_push('254700000000', Decimal('10'), 'Order-2', 'Pay')

        payload = post.call_args.kwargs['json']
        assert payload['BusinessShortCode'] == '174379'
        assert payload['PartyA'] == payload['PhoneNumber'] == '254700000000'
        assert payload['CallBackURL'].endswith('/api/payment/mpesa-callback/')
        assert post.call_args.kwargs['headers']['Authorization'] == 'Bearer token'

    def test_stk_push_request_error_propagates(self):
        import requests

        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.side_effect = requests.exceptions.ConnectionError('down')
            with pytest.raises(requests.exceptions.ConnectionError):
                client.stk_push('254700000000', Decimal('10'), 'Order-3', 'Pay')

    @pytest.mark.parametrize(
        'result_code,expected',
        [
            ('0', 'completed'),
            ('1037', 'failed'),
            ('1032', 'failed'),
            ('1', 'failed'),
            # A code we do not know, or no code at all, is not a failure:
            # the payment may still have gone through.
            (None, 'unknown'),
            ('500.001.1001', 'unknown'),
        ],
    )
    def test_check_payment_status_maps_result_codes(self, result_code, expected):
        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {'ResultCode': result_code}
            assert client.check_payment_status('ws_CO_1') == expected

        assert post.call_args.kwargs['json']['CheckoutRequestID'] == 'ws_CO_1'

    def test_query_transaction_status_returns_a_definitive_reversal_status(self):
        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {
                'ResponseCode': '0',
                'ConversationID': 'CONV-QUERY',
                'ResultParameters': {'ResultParameter': [
                    {'Key': 'TransactionStatus', 'Value': 'Reversed'},
                ]},
            }
            result = client.query_transaction_status('R-1', conversation_id='CONV-OLD')

        assert result['success'] is True
        assert result['status'] == 'reversed'
        payload = post.call_args.kwargs['json']
        assert payload['TransactionID'] == 'R-1'
        assert payload['OriginatorConversationID'] == 'CONV-OLD'
        assert payload['CommandID'] == 'TransactionStatusRequest'
        # The status answer must never reach the reversal callback, which
        # would read ResultCode 0 as a successful reversal.
        assert payload['ResultURL'].endswith('/api/payment/webhooks/mpesa/status/')

    def test_query_transaction_status_does_not_mistake_completed_for_reversed(self):
        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {
                'ResponseCode': '0',
                'ResultParameters': {'ResultParameter': [
                    {'Key': 'TransactionStatus', 'Value': 'Completed'},
                ]},
            }
            result = client.query_transaction_status('R-1')

        # The original payment completing says nothing about the reversal.
        assert result['status'] is None

    def test_check_payment_status_request_error_propagates(self):
        import requests

        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.side_effect = requests.exceptions.Timeout('slow')
            with pytest.raises(requests.exceptions.Timeout):
                client.check_payment_status('ws_CO_1')

    def test_process_refund_maps_the_response(self):
        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {
                'ResponseCode': '0',
                'ResponseDescription': 'accepted',
                'ConversationID': 'conv-1',
                'OriginatorConversationID': 'orig-1',
            }
            result = client.process_refund('TX-1', Decimal('25.00'), 'customer request')

        assert result == {
            'success': True,
            'message': 'accepted',
            'refund_id': 'conv-1',
            'conversation_id': 'conv-1',
            'originator_conversation_id': 'orig-1',
        }
        payload = post.call_args.kwargs['json']
        assert payload['Amount'] == '25.00'
        assert payload['TransactionID'] == 'TX-1'
        assert payload['ResultURL'].endswith('/api/payment/webhooks/mpesa/reversal/')

    def test_process_refund_error_propagates(self):
        import requests

        client = self._client()

        with patch('payment.mpesa.requests.post') as post:
            post.side_effect = requests.exceptions.ConnectionError('down')
            with pytest.raises(requests.exceptions.ConnectionError):
                client.process_refund('TX-1', Decimal('25.00'), 'reason')

    @pytest.mark.parametrize(
        'phone,valid,cleaned',
        [
            ('254712345678', True, '254712345678'),
            ('+254 712 345 678', True, '254712345678'),
            ('0712345678', False, None),
            ('25471234567', False, None),
            ('15551234567', False, None),
        ],
    )
    def test_validate_phone_number(self, phone, valid, cleaned):
        client = self._client()
        assert client.validate_phone_number(phone) == (valid, cleaned)


class TestPaymentAPI:
    def test_list_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/")
        assert resp.status_code == 401

    def test_list_authenticated(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        resp = client.get(
            "/api/payment/transactions/",
        )
        assert resp.status_code == 200

    def test_history_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/history/")
        assert resp.status_code == 401

    def test_history_authenticated(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        resp = client.get(
            "/api/payment/transactions/history/",
        )
        assert resp.status_code == 200

    def test_receipt_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/1/receipt/")
        assert resp.status_code == 401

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

    def test_receipt_exposes_the_serializer_contract(self, client, jwt_client_factory):
        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='completed')

        response = jwt_client_factory(user).get(
            f'/api/payment/transactions/{transaction.transaction_id}/receipt/',
        )

        assert response.status_code == 200
        assert response.data['transaction_id'] == transaction.transaction_id
        assert response.data['status'] == 'completed'
        assert response.data['customer_name'] == user.full_name
        assert response.data['payment_method_details']['type'] == 'M-Pesa'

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
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
            response = client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('CALLBACK-1', amount=transaction.amount),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == 'RECEIPT-1'
        assert order.payment_status is True
        assert order.payment_date is not None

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
                self._callback_payload('CALLBACK-CONSUME', amount=transaction.amount),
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
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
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
                self._callback_payload('CALLBACK-REFUNDED', amount=transaction.amount),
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
                self._callback_payload('CALLBACK-AMOUNT', amount=Decimal('50.00')),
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
            mpesa_client.return_value.query_payment_status.return_value = {'status': 'completed', 'receipt': None}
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
                self._callback_payload('CALLBACK-FORGED', result_code='1032'),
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
                self._callback_payload('CALLBACK-UNVERIFIED', result_code='1032'),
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
                self._callback_payload('CALLBACK-CANCELED', amount=transaction.amount),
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
                self._callback_payload('M1-FIRST', amount=first.amount),
                content_type='application/json',
            )
            client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('M1-SECOND', amount=second.amount),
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
                self._callback_payload('M2-RACE', amount=transaction.amount),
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
                self._callback_payload('M3-WRONG-RECEIPT', amount=transaction.amount),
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
                self._callback_payload(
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
                self._callback_payload(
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
                self._callback_payload('M3-UNVERIFIED', amount=transaction.amount),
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
                self._callback_payload('M2-LATE', result_code='1032'),
                content_type='application/json',
            )
        transaction.refresh_from_db()
        assert transaction.status == 'failed'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.check_payment_status.return_value = 'completed'
            client.post(
                '/api/payment/mpesa-callback/',
                self._callback_payload('M2-LATE', amount=transaction.amount),
                content_type='application/json',
            )

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert transaction.mpesa_receipt == 'RECEIPT-1'
        assert order.payment_status is True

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

    def test_refund_is_editable_in_django_admin(self):
        from django.contrib import admin

        from orders.models import Refund

        assert Refund in admin.site._registry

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

    def test_transaction_evidence_cannot_be_modified_or_deleted(self, client, jwt_client_factory):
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

        patch_response = jwt_client_factory(user).patch(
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
        )
        delete_response = jwt_client_factory(user).delete(
            url,
        )

        assert patch_response.status_code == 405
        assert delete_response.status_code == 405
        transaction.refresh_from_db()
        for field, value in original.items():
            assert getattr(transaction, field) == value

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
                self._callback_payload('CR-F2', result_code='1032'),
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

    @staticmethod
    def _reversal_payload(conversation_id, receipt):
        return {'Result': {
            'ConversationID': conversation_id,
            'TransactionID': receipt,
            'ResultCode': 0,
        }}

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
            client, self._reversal_payload('CONV-R1', 'R-LATE')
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
        _post_reversal(client, self._reversal_payload('CONV-P1', 'R-CUM'))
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

        _post_reversal(client, self._reversal_payload('CONV-P2', 'R-CUM'))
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

        _post_reversal(client, self._reversal_payload('CONV-DUP', 'R-DUP'))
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

    def test_receipt_alone_cannot_settle_a_reversal(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-FALLBACK',
            reversal_conversation_id='CONV-FALLBACK',
            refund_amount=Decimal('100.00'),
        )

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                # Daraja does not always echo the ConversationID, and the
                # payer knows the receipt: it only locates the claim.
                {'Result': {'TransactionID': 'R-FALLBACK', 'ResultCode': 0}},
                content_type='application/json',
            )

        assert response.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('0.00')
        assert order.status == 'pending'
        assert order.payment_status is True
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()

    def test_delayed_reversal_callback_does_not_settle_a_new_claim(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-SAME-PAYMENT',
            reversal_conversation_id='CONV-NEW',
            refund_amount=Decimal('30.00'),
            refunded_amount=Decimal('10.00'),
        )
        # The earlier partial reversal was already settled and counted.
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=order,
            action='partial_refund_confirmed',
            details={
                'conversation_id': 'CONV-OLD',
                'amount': '10.00',
                'refunded_total': '10.00',
            },
        )

        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-OLD',
                'TransactionID': 'R-SAME-PAYMENT',
                'ResultCode': 0,
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        # The receipt is shared by both reversals, the reversal id is not:
        # the old callback must not finalise the new claim.
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('10.00')

    def test_replayed_reversal_without_conversation_id_does_not_settle_a_new_claim(
        self, client
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-SAME-PAYMENT-2',
            reversal_conversation_id='CONV-NEW-2',
            refund_amount=Decimal('30.00'),
            refunded_amount=Decimal('10.00'),
        )
        PaymentAuditLog.objects.create(
            transaction=transaction,
            order=order,
            action='partial_refund_confirmed',
            details={'amount': '10.00', 'refunded_total': '10.00'},
        )

        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {'TransactionID': 'R-SAME-PAYMENT-2', 'ResultCode': 0}},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('10.00')

    def test_reversal_timed_out_description_without_result_type_keeps_claim(
        self, client
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-TIMED-OUT',
            reversal_conversation_id='CONV-TIMED-OUT',
            refund_amount=Decimal('100.00'),
        )

        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-TIMED-OUT',
                'TransactionID': 'R-TIMED-OUT',
                'ResultCode': 1,
                'ResultDesc': 'The service request timed out.',
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_timeout'
        ).exists()

    def test_reversal_timeout_keeps_the_claim_for_a_later_success(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        transaction = TransactionFactory(
            user=user,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-TIMEOUT',
            reversal_conversation_id='CONV-TIMEOUT',
            refund_amount=Decimal('100.00'),
        )

        timeout = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-TIMEOUT',
                'TransactionID': 'R-TIMEOUT',
                'ResultCode': 1,
                'ResultType': 1,
                'ResultDesc': 'The service request timed out.',
            }},
            content_type='application/json',
        )

        assert timeout.status_code == 200
        transaction.refresh_from_db()
        # A timeout is not a rejection: the claim survives so a retry cannot
        # issue a second reversal for the same money.
        assert transaction.status == 'refund_pending'
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_timeout'
        ).exists()

        _post_reversal(
            client, self._reversal_payload('CONV-TIMEOUT', 'R-TIMEOUT')
        )
        transaction.refresh_from_db()
        assert transaction.status == 'refunded'


class TestReversalCallbackHardening:
    """An unauthenticated reversal callback may locate, never settle.

    The receipt is on the payer's SMS, so only the Daraja-issued conversation
    ids may attribute a callback to a claim, and a success is only applied
    after the provider confirms the reversal.
    """

    @staticmethod
    def _claim(**overrides):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)
        fields = {
            'user': user,
            'order': order,
            'status': 'refund_pending',
            'amount': Decimal('100.00'),
            'mpesa_receipt': 'R-CLAIM',
            'reversal_conversation_id': 'CONV-CLAIM',
            'reversal_originator_conversation_id': 'ORIG-CLAIM',
            'refund_amount': Decimal('100.00'),
        }
        fields.update(overrides)
        return order, TransactionFactory(**fields)

    @staticmethod
    def _success_payload(conversation_id='CONV-CLAIM', receipt='R-CLAIM'):
        return {'Result': {
            'ConversationID': conversation_id,
            'TransactionID': receipt,
            'ResultCode': 0,
        }}

    def test_forged_callback_with_the_stored_receipt_does_not_settle(
        self, client
    ):
        order, transaction = self._claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                {'Result': {
                    'ConversationID': 'CONV-FORGED',
                    'OriginatorConversationID': 'ORIG-FORGED',
                    'TransactionID': 'R-CLAIM',
                    'ResultCode': 0,
                }},
                content_type='application/json',
            )

        assert response.status_code == 200
        # The ids name no in-flight reversal: the provider is not even asked.
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('0.00')
        assert order.status == 'pending'
        assert order.payment_status is True
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()

    @pytest.mark.parametrize(
        'provider_answer', ['unreachable', 'ambiguous', 'rejected']
    )
    def test_matching_ids_but_unconfirmed_success_keeps_the_claim(
        self, client, provider_answer
    ):
        order, transaction = self._claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            if provider_answer == 'unreachable':
                mpesa_client.return_value.query_transaction_status.side_effect = (
                    Exception('Daraja is down')
                )
            else:
                mpesa_client.return_value.query_transaction_status.return_value = {
                    'success': True,
                    'status': (
                        'rejected' if provider_answer == 'rejected' else None
                    ),
                    'message': 'accepted',
                }
            response = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                self._success_payload(),
                content_type='application/json',
            )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        # Fail closed: the money may or may not have moved.
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('0.00')
        assert order.status == 'pending'
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_unverified'
        ).exists()

    @pytest.mark.parametrize(
        'id_field,id_value',
        [
            ('ConversationID', 'CONV-CLAIM'),
            ('OriginatorConversationID', 'ORIG-CLAIM'),
        ],
    )
    def test_provider_confirmed_reversal_settles_exactly_once(
        self, client, id_field, id_value
    ):
        order, transaction = self._claim()
        payload = {'Result': {
            id_field: id_value,
            'TransactionID': 'R-CLAIM',
            'ResultCode': 0,
        }}

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_transaction_status.return_value = {
                'success': True,
                'status': 'reversed',
                'message': 'reversed',
            }
            first = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                payload,
                content_type='application/json',
            )
            # A replay of the same callback must not count it twice.
            second = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                payload,
                content_type='application/json',
            )

        assert first.status_code == 200
        assert second.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        assert transaction.refunded_amount == Decimal('100.00')
        assert order.status == 'refunded'
        assert order.payment_status is False
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).count() == 1
        # The query names the stored ids, never the callback body.
        assert mpesa_client.return_value.query_transaction_status.call_args.kwargs == {
            'transaction_id': 'R-CLAIM',
            'conversation_id': 'CONV-CLAIM',
        }

    def test_genuine_failure_after_a_forged_attempt_is_applied(self, client):
        order, transaction = self._claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            forged = client.post(
                '/api/payment/webhooks/mpesa/reversal/',
                {'Result': {
                    'ConversationID': 'CONV-FORGED',
                    'TransactionID': 'R-CLAIM',
                    'ResultCode': 0,
                }},
                content_type='application/json',
            )
        assert forged.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'

        # The claim is still open, so the real rejection is not discarded.
        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-CLAIM',
                'TransactionID': 'R-CLAIM',
                'ResultCode': 1,
                'ResultDesc': 'Reversal rejected',
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'completed'
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_failed'
        ).exists()

    @pytest.mark.parametrize(
        'url',
        [
            '/api/payment/webhooks/mpesa/reversal/',
            '/api/payment/reversal-callback/',
            '/api/payment/timeout-callback/',
            '/api/payment/webhooks/mpesa/status/',
        ],
    )
    def test_callback_aliases_cannot_settle_from_the_body(self, client, url):
        order, transaction = self._claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            response = client.post(
                url,
                {'Result': {
                    'TransactionID': 'R-CLAIM',
                    'ResultCode': 0,
                    'ResultDesc': 'The service request timed out.',
                }},
                content_type='application/json',
            )

        assert response.status_code == 200
        mpesa_client.assert_not_called()
        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert order.status == 'pending'
        assert not PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()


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


class TestReconcileRefunds:
    """A refund claim stuck in refund_pending must be recoverable."""

    @staticmethod
    def _stuck_claim(
        *, receipt='R-STUCK', conversation='CONV-STUCK', status='refund_pending'
    ):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status=status,
            mpesa_receipt=receipt,
            reversal_conversation_id=conversation,
            refund_amount=Decimal('100.00'),
        )
        Transaction.objects.filter(pk=transaction.pk).update(
            updated_at=timezone.now() - timedelta(hours=2)
        )
        return order, transaction

    def test_provider_confirmed_reversal_finalises_the_claim(self):
        from django.core.management import call_command

        order, transaction = self._stuck_claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_transaction_status.return_value = {
                'success': True,
                'status': 'reversed',
                'conversation_id': 'CONV-STUCK',
                'message': 'accepted',
            }
            call_command('reconcile_refunds')

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'refunded'
        assert order.status == 'refunded'
        assert mpesa_client.return_value.query_transaction_status.call_args.kwargs == {
            'transaction_id': 'R-STUCK',
            'conversation_id': 'CONV-STUCK',
        }
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_confirmed'
        ).exists()

    def test_provider_rejected_reversal_reopens_the_claim(self):
        from django.core.management import call_command

        order, transaction = self._stuck_claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_transaction_status.return_value = {
                'success': True,
                'status': 'rejected',
                'message': 'rejected',
            }
            call_command(
                'reconcile_refunds', transaction=transaction.transaction_id
            )

        transaction.refresh_from_db()
        order.refresh_from_db()
        assert transaction.status == 'completed'
        assert order.payment_status is True
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_reopened'
        ).exists()

    def test_inconclusive_provider_answer_keeps_the_claim(self):
        from django.core.management import call_command

        _, transaction = self._stuck_claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_transaction_status.return_value = {
                'success': True,
                'status': None,
                'message': 'accepted',
            }
            call_command('reconcile_refunds')

        transaction.refresh_from_db()
        # A second reversal would refund the same money twice: keep it.
        assert transaction.status == 'refund_pending'
        assert PaymentAuditLog.objects.filter(
            transaction=transaction, action='refund_reconcile_pending'
        ).exists()

    def test_unreachable_provider_keeps_the_claim(self):
        from django.core.management import call_command

        _, transaction = self._stuck_claim()

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.query_transaction_status.side_effect = Exception('down')
            call_command('reconcile_refunds')

        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'

    def test_status_query_result_is_audited_without_changing_the_claim(
        self, client
    ):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-STATUS',
            reversal_conversation_id='CONV-STATUS',
            refund_amount=Decimal('100.00'),
        )

        response = client.post(
            '/api/payment/webhooks/mpesa/status/',
            {'Result': {
                'ResultCode': 0,
                'ConversationID': 'CONV-NEW',
                'OriginatorConversationID': 'CONV-STATUS',
                'TransactionID': 'R-STATUS',
                'ResultParameters': {'ResultParameter': [
                    {'Key': 'TransactionStatus', 'Value': 'Reversed'},
                ]},
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        # A status answer is not a reversal result: the claim stays for an
        # operator (or a later definitive callback) to settle.
        assert transaction.status == 'refund_pending'
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='refund_status_result'
        )
        assert audit.details['reversal_status'] == 'reversed'

    @pytest.mark.parametrize('resolve', ['reversed', 'rejected'])
    def test_originator_only_replay_cannot_settle_a_reconciled_claim(
        self, client, resolve
    ):
        from django.core.management import call_command

        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            amount=Decimal('50.00'),
            mpesa_receipt='R-50-ORIG',
            reversal_conversation_id='CONV-OLD',
            reversal_originator_conversation_id='ORIG-OLD',
            refund_amount=Decimal('30.00'),
        )
        call_command(
            'reconcile_refunds',
            transaction=transaction.transaction_id,
            resolve=resolve,
            reason='checked in the Daraja portal',
        )
        transaction.refresh_from_db()
        refunded_before = transaction.refunded_amount
        assert refunded_before == (
            Decimal('30.00') if resolve == 'reversed' else Decimal('0.00')
        )

        # A new 30 claim starts.
        Transaction.objects.filter(pk=transaction.pk).update(
            status='refund_pending',
            refund_amount=Decimal('30.00'),
            reversal_conversation_id='',
            reversal_originator_conversation_id='',
        )
        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                # Daraja may send only the originator id.
                'OriginatorConversationID': 'ORIG-OLD',
                'TransactionID': 'R-50-ORIG',
                'ResultCode': 0,
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        # The earlier reversal was already settled: the replay must not
        # count it again (the probe went 30 -> 60 on a 50 payment).
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == refunded_before

    @pytest.mark.parametrize('resolve', ['reversed', 'rejected'])
    def test_delayed_callback_cannot_settle_a_claim_settled_by_the_command(
        self, client, resolve
    ):
        from django.core.management import call_command

        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            amount=Decimal('50.00'),
            mpesa_receipt='R-50-REPLAY',
            reversal_conversation_id='CONV-OLD',
            refund_amount=Decimal('30.00'),
        )
        call_command(
            'reconcile_refunds',
            transaction=transaction.transaction_id,
            resolve=resolve,
            reason='checked in the Daraja portal',
        )
        transaction.refresh_from_db()
        refunded_before = transaction.refunded_amount
        assert refunded_before == (
            Decimal('30.00') if resolve == 'reversed' else Decimal('0.00')
        )

        # A new claim starts: the refund endpoint clears the conversation id.
        Transaction.objects.filter(pk=transaction.pk).update(
            status='refund_pending',
            refund_amount=Decimal('30.00'),
            reversal_conversation_id='',
        )
        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-OLD',
                'TransactionID': 'R-50-REPLAY',
                'ResultCode': 0,
            }},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        order.refresh_from_db()
        # The old reversal was already settled: its delayed callback must not
        # count it again (the probe went 30 -> 60 on a 50 payment).
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == refunded_before

    def test_resolve_requires_a_transaction(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        self._stuck_claim()

        with pytest.raises(CommandError):
            call_command('reconcile_refunds', resolve='rejected')

        # Nothing was applied to the stale claim.
        transaction = Transaction.objects.get(status='refund_pending')
        assert transaction.status == 'refund_pending'

    def test_manual_resolve_reopens_the_claim_for_a_retry(
        self, client, jwt_client_factory
    ):
        from django.core.management import call_command

        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        RefundFactory(order=order, status='approved')
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            mpesa_receipt='R-MANUAL',
            refund_amount=Decimal('100.00'),
        )

        call_command(
            'reconcile_refunds',
            transaction=transaction.transaction_id,
            resolve='rejected',
            reason='Daraja shows no reversal',
        )

        transaction.refresh_from_db()
        assert transaction.status == 'completed'
        audit = PaymentAuditLog.objects.get(
            transaction=transaction, action='refund_reopened'
        )
        assert audit.details['source'] == 'manual'
        assert audit.details['reason'] == 'Daraja shows no reversal'

        with patch('payment.views.MpesaClient') as mpesa_client:
            mpesa_client.return_value.process_refund.return_value = {
                'success': True,
                'conversation_id': 'CONV-RETRY',
            }
            response = jwt_client_factory(admin).post(
                f'/api/payment/transactions/{transaction.transaction_id}/refund/',
                {'reason': 'Retry'},
                content_type='application/json',
            )
        assert response.status_code == 202

    def test_replay_with_the_other_id_cannot_settle_a_new_claim(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            amount=Decimal('50.00'),
            mpesa_receipt='R-50-BOTH',
            reversal_conversation_id='CONV-OLD',
            reversal_originator_conversation_id='ORIG-OLD',
            refund_amount=Decimal('30.00'),
        )

        # The reversal is settled by a callback carrying only the originator id.
        first = _post_reversal(
            client,
            {'Result': {
                'OriginatorConversationID': 'ORIG-OLD',
                'TransactionID': 'R-50-BOTH',
                'ResultCode': 0,
            }},
        )
        assert first.status_code == 200
        transaction.refresh_from_db()
        assert transaction.refunded_amount == Decimal('30.00')

        # A new claim starts.
        Transaction.objects.filter(pk=transaction.pk).update(
            status='refund_pending',
            refund_amount=Decimal('30.00'),
            reversal_conversation_id='',
            reversal_originator_conversation_id='',
        )
        # Replay the same reversal with the other id field.
        second = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-OLD',
                'TransactionID': 'R-50-BOTH',
                'ResultCode': 0,
            }},
            content_type='application/json',
        )

        assert second.status_code == 200
        transaction.refresh_from_db()
        # The settlement recorded the claim's stored ids, so the replay is
        # recognised and not counted again (probe: 30 -> 60).
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('30.00')

    def test_stale_failure_replay_cannot_reopen_a_new_claim(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            amount=Decimal('50.00'),
            mpesa_receipt='R-50-FAIL',
            reversal_conversation_id='CONV-OLD',
            reversal_originator_conversation_id='ORIG-OLD',
            refund_amount=Decimal('30.00'),
        )

        # An ORIG-only failure callback reopens the claim.
        client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'OriginatorConversationID': 'ORIG-OLD',
                'TransactionID': 'R-50-FAIL',
                'ResultCode': 1,
            }},
            content_type='application/json',
        )
        transaction.refresh_from_db()
        assert transaction.status == 'completed'

        # A new claim starts.
        Transaction.objects.filter(pk=transaction.pk).update(
            status='refund_pending',
            refund_amount=Decimal('30.00'),
            reversal_conversation_id='',
            reversal_originator_conversation_id='',
        )
        # The stale failure is replayed with the other id field.
        client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {
                'ConversationID': 'CONV-OLD',
                'TransactionID': 'R-50-FAIL',
                'ResultCode': 1,
            }},
            content_type='application/json',
        )

        transaction.refresh_from_db()
        # Reopening would enable a second reversal for the new claim.
        assert transaction.status == 'refund_pending'

    def test_receipt_only_replay_cannot_settle_a_claim_after_manual_reject(
        self, client
    ):
        from django.core.management import call_command

        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, payment_status=True)
        transaction = TransactionFactory(
            user=admin,
            order=order,
            status='refund_pending',
            amount=Decimal('50.00'),
            mpesa_receipt='R-50-F2',
            reversal_conversation_id='CONV-F2',
            reversal_originator_conversation_id='ORIG-F2',
            refund_amount=Decimal('30.00'),
        )
        call_command(
            'reconcile_refunds',
            transaction=transaction.transaction_id,
            resolve='rejected',
            reason='Daraja shows no reversal',
        )
        transaction.refresh_from_db()
        assert transaction.refunded_amount == Decimal('0.00')

        Transaction.objects.filter(pk=transaction.pk).update(
            status='refund_pending',
            refund_amount=Decimal('30.00'),
            reversal_conversation_id='',
            reversal_originator_conversation_id='',
        )
        # Receipt only: no id to attribute it to the new claim.
        response = client.post(
            '/api/payment/webhooks/mpesa/reversal/',
            {'Result': {'TransactionID': 'R-50-F2', 'ResultCode': 0}},
            content_type='application/json',
        )

        assert response.status_code == 200
        transaction.refresh_from_db()
        assert transaction.status == 'refund_pending'
        assert transaction.refunded_amount == Decimal('0.00')


class TestMpesaStatusResultThrottle:
    def test_anonymous_status_result_webhook_is_throttled(self, client, monkeypatch):
        _set_throttle_rate(monkeypatch, 'mpesa_status_result', '1/min')
        payload = {'Result': {'ResultCode': 0, 'TransactionID': 'R-THROTTLE'}}

        first = client.post(
            '/api/payment/webhooks/mpesa/status/',
            payload,
            content_type='application/json',
        )
        second = client.post(
            '/api/payment/webhooks/mpesa/status/',
            payload,
            content_type='application/json',
        )

        assert first.status_code == 200
        assert second.status_code == 429


class TestMpesaCallbackThrottles:
    @pytest.mark.parametrize(
        'scope, url, payload',
        [
            (
                'mpesa_callback',
                '/api/payment/mpesa-callback/',
                {'Body': {'stkCallback': {
                    'CheckoutRequestID': 'THROTTLE-UNKNOWN',
                    'ResultCode': 0,
                    'CallbackMetadata': {'Item': []},
                }}},
            ),
            (
                'mpesa_callback',
                '/api/payment/webhooks/mpesa/confirmation/',
                {'TransID': 'C2B-THROTTLE'},
            ),
            (
                'mpesa_validation',
                '/api/payment/webhooks/mpesa/validation/',
                {'TransID': 'TXN-THROTTLE', 'TransAmount': '100.00'},
            ),
            (
                'mpesa_reversal_callback',
                '/api/payment/webhooks/mpesa/reversal/',
                {'Result': {'ResultCode': 0, 'TransactionID': 'R-THROTTLE'}},
            ),
        ],
    )
    def test_anonymous_webhook_is_throttled(
        self, client, monkeypatch, scope, url, payload
    ):
        _set_throttle_rate(monkeypatch, scope, '1/min')

        first = client.post(url, payload, content_type='application/json')
        second = client.post(url, payload, content_type='application/json')

        assert first.status_code == 200
        assert second.status_code == 429

    def test_callback_alias_shares_the_callback_throttle_scope(
        self, client, monkeypatch
    ):
        _set_throttle_rate(monkeypatch, 'mpesa_callback', '1/min')

        first = client.post(
            '/api/payment/mpesa-callback/',
            {'Body': {'stkCallback': {
                'CheckoutRequestID': 'THROTTLE-ALIAS',
                'ResultCode': 0,
                'CallbackMetadata': {'Item': []},
            }}},
            content_type='application/json',
        )
        second = client.post(
            '/api/payment/webhooks/mpesa/confirmation/',
            {'TransID': 'C2B-THROTTLE-ALIAS'},
            content_type='application/json',
        )

        assert first.status_code == 200
        assert second.status_code == 429

    def test_callback_throttle_bucket_is_per_source_ip(self, client, monkeypatch):
        _set_throttle_rate(monkeypatch, 'mpesa_validation', '1/min')
        payload = {'TransID': 'TXN-THROTTLE-IP', 'TransAmount': '100.00'}

        first = client.post(
            '/api/payment/webhooks/mpesa/validation/',
            payload,
            content_type='application/json',
        )
        same_ip = client.post(
            '/api/payment/webhooks/mpesa/validation/',
            payload,
            content_type='application/json',
        )
        other_ip = client.post(
            '/api/payment/webhooks/mpesa/validation/',
            payload,
            content_type='application/json',
            REMOTE_ADDR='10.0.0.9',
        )

        assert first.status_code == 200
        assert same_ip.status_code == 429
        assert other_ip.status_code == 200
