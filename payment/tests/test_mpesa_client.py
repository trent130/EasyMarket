from decimal import Decimal
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.django_db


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
