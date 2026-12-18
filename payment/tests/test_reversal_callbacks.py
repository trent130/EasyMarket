from decimal import Decimal
from unittest.mock import patch

import pytest

from payment.models import PaymentAuditLog
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    TransactionFactory,
)

from .helpers import (
    _post_reversal,
    _reversal_payload,
)

pytestmark = pytest.mark.django_db


class TestReversalSettlement:
    """A reversal callback only settles the claim its Daraja ids identify."""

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
            client, _reversal_payload('CONV-TIMEOUT', 'R-TIMEOUT')
        )
        transaction.refresh_from_db()
        assert transaction.status == 'refunded'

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
