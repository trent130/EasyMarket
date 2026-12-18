from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from payment.models import PaymentAuditLog, Transaction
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
