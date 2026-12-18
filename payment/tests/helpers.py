from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

from rest_framework.settings import api_settings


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
    with _patch_mpesa_client() as mpesa_client:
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

def _callback_payload(checkout_request_id, amount=None, result_code='0'):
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

def _reversal_payload(conversation_id, receipt):
    return {'Result': {
        'ConversationID': conversation_id,
        'TransactionID': receipt,
        'ResultCode': 0,
    }}


@contextmanager
def _patch_mpesa_client():
    """Patch MpesaClient everywhere the payment views package uses it.

    The views used to live in one module with a single patch target. After
    the split the same client is resolved from several sub-modules, so one
    shared mock is installed in each of them to keep the old semantics.
    """
    mock = MagicMock()
    targets = (
        'payment.views.payment_state.MpesaClient',
        'payment.views.refunds.MpesaClient',
        'payment.views.viewsets.MpesaClient',
    )
    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(target, mock))
        yield mock
