import base64
import logging
from datetime import datetime

import requests
from django.conf import settings
from django.core.cache import cache
from requests.auth import HTTPBasicAuth

from .config import (
    CACHE_SETTINGS,
    MPESA_AUTH_URL,
    MPESA_QUERY_URL,
    MPESA_REVERSAL_URL,
    MPESA_STK_PUSH_URL,
    MPESA_TRANSACTION_STATUS_URL,
)

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT_SECONDS = 30

# Daraja result codes that definitively mean the payment did not happen.
# Anything else (a new code, a missing code, an HTTP-level oddity) is
# unknown: the money may still have moved, so no caller may treat it as a
# failure.
KNOWN_FAILURE_RESULT_CODES = frozenset({
    '1',     # Insufficient funds / generic failure
    '1019',  # Transaction expired
    '1025',  # System error, try again
    '1032',  # Request cancelled by the user
    '1037',  # Timeout waiting for the user
    '2001',  # Wrong PIN entered
    '9999',  # Internal error
})


def map_result_code(result_code):
    """Map a Daraja result code to completed, failed or unknown."""
    code = str(result_code if result_code is not None else '').strip()
    if code == '0':
        return 'completed'
    if code in KNOWN_FAILURE_RESULT_CODES:
        return 'failed'
    return 'unknown'


def _result_receipt(result):
    """Extract the provider's own receipt number from a Daraja answer."""
    if not isinstance(result, dict):
        return None
    params = result.get('ResultParameters')
    items = params.get('ResultParameter') if isinstance(params, dict) else None
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get('Key') in {'ReceiptNo', 'MpesaReceiptNumber'}:
            value = item.get('Value')
            # Same bound as Transaction.mpesa_receipt.
            return str(value)[:50] if value else None
    return None


def reversal_status_from_result(result):
    """Extract a definitive reversal status from a Daraja answer, if any.

    ``TransactionStatus`` describes the original payment, so only explicit
    reversal/failure values are mapped; "completed" says nothing about the
    reversal and stays unknown.
    """
    if not isinstance(result, dict):
        return None
    params = result.get('ResultParameters')
    items = params.get('ResultParameter') if isinstance(params, dict) else None
    if not isinstance(items, list):
        return None
    values = {
        item.get('Key'): item.get('Value')
        for item in items
        if isinstance(item, dict)
    }
    raw_status = str(values.get('TransactionStatus') or '').strip().lower()
    if raw_status in {'reversed', 'reversal completed'}:
        return 'reversed'
    if raw_status in {'failed', 'rejected', 'cancelled', 'canceled'}:
        return 'rejected'
    return None


class MpesaClient:
    def __init__(self):
        self.business_shortcode = settings.MPESA_SHORTCODE
        self.consumer_key = settings.MPESA_CONSUMER_KEY
        self.consumer_secret = settings.MPESA_CONSUMER_SECRET
        self.passkey = settings.MPESA_PASSKEY
        # API endpoints
        self.access_token_url = MPESA_AUTH_URL
        self.stk_push_url = MPESA_STK_PUSH_URL
        self.query_url = MPESA_QUERY_URL
        # The provider's own receipt from the last status query, when Daraja
        # sent one. Callback-body receipts must not be treated as confirmed
        # unless they match it.
        self.last_receipt = None
        # Get access token on initialization
        self.access_token = self._get_access_token()

    def _get_access_token(self):
        """Get the OAuth access token, reusing a cached one when possible.

        Daraja tokens are valid for about an hour, so fetching a new one for
        every client instance would add a request to each payment action and
        invite rate limiting. Any cache failure (e.g. Redis down) falls back
        to fetching a fresh token instead of breaking payments.
        """
        cache_key = CACHE_SETTINGS['access_token_key']
        try:
            cached = cache.get(cache_key)
        except Exception:
            logger.warning(
                'M-Pesa token cache unavailable; fetching a fresh token',
                exc_info=True,
            )
            cached = None
        if cached:
            return cached
        try:
            response = requests.get(
                self.access_token_url,
                auth=HTTPBasicAuth(
                    self.consumer_key,
                    self.consumer_secret
                ),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            result = response.json()
            token = result.get('access_token')
        except requests.exceptions.RequestException as e:
            logger.error(f"Error getting access token: {str(e)}")
            raise
        if token:
            try:
                cache.set(
                    cache_key,
                    token,
                    CACHE_SETTINGS['access_token_timeout'],
                )
            except Exception:
                logger.warning(
                    'Could not cache the M-Pesa access token', exc_info=True
                )
        return token

    def _generate_password(self):
        """Generate password for STK push"""
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        password_str = f"{self.business_shortcode}{self.passkey}{timestamp}"
        password_bytes = password_str.encode('ascii')
        return base64.b64encode(password_bytes).decode('utf-8'), timestamp

    def stk_push(self, phone_number, amount, account_reference, transaction_desc):
        """Initiate STK push payment request"""
        try:
            password, timestamp = self._generate_password()
            headers = {
                'Authorization': f'Bearer {self.access_token}',
                'Content-Type': 'application/json'
            }
            payload = {
                "BusinessShortCode": self.business_shortcode,
                "Password": password,
                "Timestamp": timestamp,
                "TransactionType": "CustomerPayBillOnline",
                # Daraja expects a decimal string; int() would truncate cents.
                "Amount": str(amount),
                "PartyA": phone_number,
                "PartyB": self.business_shortcode,
                "PhoneNumber": phone_number,
                "CallBackURL": f"{settings.PAYMENT_HOST}/api/payment/mpesa-callback/",
                "AccountReference": account_reference,
                "TransactionDesc": transaction_desc
            }
            response = requests.post(
                self.stk_push_url,
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"STK push error: {str(e)}")
            raise

    def query_payment_status(self, checkout_request_id):
        """Query an STK push: mapped status plus the provider's receipt.

        Daraja's query answer usually carries no receipt number; it is None
        when absent. Callers must not treat a callback-body receipt as
        confirmed unless it matches this provider-side value.
        """
        try:
            password, timestamp = self._generate_password()
            headers = {
                'Authorization': f'Bearer {self.access_token}',
                'Content-Type': 'application/json'
            }
            payload = {
                "BusinessShortCode": self.business_shortcode,
                "Password": password,
                "Timestamp": timestamp,
                "CheckoutRequestID": checkout_request_id
            }
            response = requests.post(
                self.query_url,
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            result = response.json()
            self.last_receipt = _result_receipt(result)
            return {
                'status': map_result_code(result.get('ResultCode')),
                'receipt': self.last_receipt,
            }
        except requests.exceptions.RequestException as e:
            logger.error(f"Payment status check error: {str(e)}")
            raise

    def check_payment_status(self, checkout_request_id):
        """Check status of STK push payment"""
        return self.query_payment_status(checkout_request_id)['status']

    def process_refund(self, transaction_id, amount, remarks):
        """Process M-Pesa refund"""
        try:
            headers = {
                'Authorization': f'Bearer {self.access_token}',
                'Content-Type': 'application/json'
            }
            payload = {
                "InitiatorName": settings.MPESA_INITIATOR_USERNAME,
                "SecurityCredential": settings.MPESA_INITIATOR_SECURITY_CREDENTIALS,
                "CommandID": "TransactionReversal",
                "TransactionID": transaction_id,
                "Amount": str(amount),
                "ReceiverParty": self.business_shortcode,
                "RecieverIdentifierType": "11",
                # Must match a routed URL: the reversal result is what
                # finalises a refund, not the initial API response.
                "ResultURL": f"{settings.PAYMENT_HOST}/api/payment/webhooks/mpesa/reversal/",
                "QueueTimeOutURL": f"{settings.PAYMENT_HOST}/api/payment/timeout-callback/",
                "Remarks": remarks,
                "Occasion": ""
            }
            response = requests.post(
                MPESA_REVERSAL_URL,
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            result = response.json()
            return {
                'success': str(result.get('ResponseCode')) == "0",
                'message': result.get('ResponseDescription'),
                'refund_id': result.get('ConversationID'),
                'conversation_id': result.get('ConversationID'),
                'originator_conversation_id': result.get('OriginatorConversationID'),
            }
        except requests.exceptions.RequestException as e:
            logger.error(f"Refund processing error: {str(e)}")
            raise

    def query_transaction_status(self, transaction_id, conversation_id=''):
        """Ask Daraja for the status of a transaction.

        The definitive answer is delivered asynchronously, so the
        synchronous response usually only acknowledges the query. A status
        is returned when Daraja includes one in ResultParameters.
        """
        try:
            password, timestamp = self._generate_password()
            headers = {
                'Authorization': f'Bearer {self.access_token}',
                'Content-Type': 'application/json'
            }
            payload = {
                "BusinessShortCode": self.business_shortcode,
                "Password": password,
                "Timestamp": timestamp,
                "TransactionID": transaction_id,
                "PartyA": self.business_shortcode,
                "IdentifierType": "4",
                # The status answer is not a reversal result: route it to the
                # handler that only audits it, never to the reversal callback.
                "ResultURL": f"{settings.PAYMENT_HOST}/api/payment/webhooks/mpesa/status/",
                "QueueTimeOutURL": f"{settings.PAYMENT_HOST}/api/payment/webhooks/mpesa/status/",
                "Remarks": "Refund reconciliation",
                "Occasion": "",
                "CommandID": "TransactionStatusRequest",
            }
            if conversation_id:
                payload["OriginatorConversationID"] = conversation_id
            response = requests.post(
                MPESA_TRANSACTION_STATUS_URL,
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            result = response.json()
            return {
                'success': str(result.get('ResponseCode')) == '0',
                'message': result.get('ResponseDescription'),
                'conversation_id': result.get('ConversationID'),
                'originator_conversation_id': result.get(
                    'OriginatorConversationID'
                ),
                'status': reversal_status_from_result(result),
                'raw': result,
            }
        except requests.exceptions.RequestException as e:
            logger.error(f"Transaction status query error: {str(e)}")
            raise

    def validate_phone_number(self, phone_number):
        """Validate M-Pesa phone number format"""
        # Remove any spaces or special characters
        cleaned = ''.join(filter(str.isdigit, phone_number))
        # Check if it's a valid Kenyan phone number
        if not cleaned.startswith('254') or len(cleaned) != 12:
            return False, None
        return True, cleaned
