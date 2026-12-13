"""Resolve stale payment attempts and cancel abandoned unpaid orders.

Meant to run periodically, e.g. hourly from cron:

    0 * * * * cd /app && python manage.py expire_stale_payments

or from a scheduler/systemd timer. It only touches orders older than
PAYMENT_ATTEMPT_TTL_SECONDS (default 24h).
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils import timezone

from orders.models import Order
from payment.models import PaymentAuditLog, Transaction
from payment.views import (
    _fail_pending_transaction,
    _mark_payment_completed,
    _order_for_transaction,
    _query_provider_status,
    _record_refund_required,
)

DEFAULT_TTL_SECONDS = 24 * 60 * 60


class Command(BaseCommand):
    help = (
        'Resolve stale pending payment attempts (querying the provider first) '
        'and cancel unpaid orders whose payment window has expired, releasing '
        'their reserved stock.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--ttl',
            type=int,
            default=None,
            help=(
                'Age in seconds after which an attempt or order is stale '
                '(default: PAYMENT_ATTEMPT_TTL_SECONDS or '
                f'{DEFAULT_TTL_SECONDS}).'
            ),
        )

    def handle(self, *args, **options):
        ttl = options['ttl']
        if ttl is None:
            ttl = getattr(
                settings, 'PAYMENT_ATTEMPT_TTL_SECONDS', DEFAULT_TTL_SECONDS
            )
        cutoff = timezone.now() - timedelta(seconds=ttl)

        expired = self._expire_attempts(cutoff)
        reconciled = self._retry_unverified_successes()
        canceled = self._cancel_orders(cutoff)
        self.stdout.write(self.style.SUCCESS(
            f'Expired {expired} stale payment attempt(s); '
            f'reconciled {reconciled} unconfirmed success(es); '
            f'canceled {canceled} unpaid order(s).'
        ))

    def _expire_attempts(self, cutoff):
        expired = 0
        stale = Transaction.objects.filter(
            status='pending', timestamp__lt=cutoff
        )
        for attempt in stale.iterator():
            # Never fail an attempt the provider still considers successful.
            provider_status = _query_provider_status(attempt)
            if provider_status == 'completed':
                order = _order_for_transaction(attempt)
                if order is not None:
                    _mark_payment_completed(
                        attempt, order, attempt.user, reconcile=True
                    )
                else:
                    _record_refund_required(
                        attempt, None, '', 'order_missing'
                    )
                continue
            if provider_status == 'pending':
                # The provider is still waiting for the customer: leave it.
                continue
            if provider_status is None:
                self.stdout.write(self.style.WARNING(
                    f'Provider unreachable for {attempt.transaction_id}; '
                    'expiring it after the TTL.'
                ))
            if _fail_pending_transaction(attempt):
                expired += 1
        return expired

    def _retry_unverified_successes(self):
        """Re-query failed attempts that kept an unconfirmed success callback.

        A success callback received while Daraja was unreachable is stored as
        evidence (receipt + audit row) instead of being dropped. Retry the
        provider query on every run and only act on a definitive answer;
        unknown answers are retried again next time.
        """
        reconciled = 0
        candidates = Transaction.objects.filter(
            status='failed', audit_logs__action='unverified_success'
        ).distinct()
        for attempt in candidates.iterator():
            latest_action = (
                attempt.audit_logs.order_by('-created_at')
                .values_list('action', flat=True)
                .first()
            )
            if latest_action != 'unverified_success':
                continue
            provider_status = _query_provider_status(attempt)
            if provider_status == 'completed':
                order = _order_for_transaction(attempt)
                if order is not None:
                    done = _mark_payment_completed(
                        attempt,
                        order,
                        attempt.user,
                        mpesa_receipt=attempt.mpesa_receipt or None,
                        reconcile=True,
                    )
                else:
                    done = _record_refund_required(
                        attempt, None, attempt.mpesa_receipt, 'order_missing'
                    )
                if done:
                    reconciled += 1
            elif provider_status == 'failed':
                # Definitive answer: the money was not taken. Keep the audit
                # trail so this attempt is not queried forever.
                PaymentAuditLog.objects.create(
                    transaction=attempt,
                    order=attempt.order,
                    action='unverified_success_closed',
                    details={'provider_status': provider_status},
                )
        return reconciled

    def _cancel_orders(self, cutoff):
        canceled = 0
        candidates = Order.objects.filter(
            status='pending', payment_status=False
        ).exclude(payment_method='CASH')
        for order in candidates.iterator():
            newest_attempt = (
                order.transactions.order_by('-timestamp')
                .values_list('timestamp', flat=True)
                .first()
            )
            if (newest_attempt or order.created_at) >= cutoff:
                continue
            with db_transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                if locked.status != 'pending' or locked.payment_status:
                    continue
                if locked.transactions.filter(
                    Q(status='refund_pending') | Q(status='pending')
                ).exists():
                    continue
                locked.status = 'canceled'
                locked.cancellation_reason = (
                    locked.cancellation_reason
                    or 'Payment expired; order canceled automatically.'
                )
                locked.save(update_fields=['status', 'cancellation_reason'])
                locked.release_reserved_stock()
            canceled += 1
        return canceled
