
import pytest

from .helpers import (
    _set_throttle_rate,
)

pytestmark = pytest.mark.django_db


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
