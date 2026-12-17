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
    _query_provider_payment,
    _query_provider_status,
    _record_refund_required,
)

DEFAULT_TTL_SECONDS = 24 * 60 * 60
# Space out provider queries for unconfirmed successes and stop after a week:
# without a bound every run would keep querying Daraja forever.
UNVERIFIED_RETRY_INTERVAL_SECONDS = 60 * 60
UNVERIFIED_RETRY_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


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

        A success callback received while Daraja was unreachable is kept as
        bounded audit evidence instead of being dropped. The provider query is
        retried with a minimum interval, gives up after a week and only acts
        on a definitive answer, storing only the receipt Daraja itself returns.
        """
        reconciled = 0
        now = timezone.now()
        max_age = getattr(
            settings,
            'PAYMENT_UNVERIFIED_RETRY_MAX_AGE_SECONDS',
            UNVERIFIED_RETRY_MAX_AGE_SECONDS,
        )
        retry_interval = getattr(
            settings,
            'PAYMENT_UNVERIFIED_RETRY_INTERVAL_SECONDS',
            UNVERIFIED_RETRY_INTERVAL_SECONDS,
        )
        candidates = Transaction.objects.filter(
            status='failed', audit_logs__action='unverified_success'
        ).distinct()
        for attempt in candidates.iterator():
            success_audits = attempt.audit_logs.filter(
                action='unverified_success'
            )
            first_success = success_audits.order_by('created_at').first()
            latest_success = success_audits.order_by('-created_at').first()
            if first_success is None:
                continue
            if attempt.audit_logs.filter(
                action__in=(
                    'unverified_success_closed',
                    'unverified_success_expired',
                ),
                created_at__gt=latest_success.created_at,
            ).exists():
                continue
            # Measured from the first evidence: a replayed callback must not
            # reset the retry bound.
            age = (now - first_success.created_at).total_seconds()
            if age > max_age:
                PaymentAuditLog.objects.create(
                    transaction=attempt,
                    order=attempt.order,
                    action='unverified_success_expired',
                    details={'age_seconds': int(age)},
                )
                continue
            last_retry = attempt.audit_logs.filter(
                action='unverified_success_retry'
            ).first()
            if last_retry is not None and (
                now - last_retry.created_at
            ).total_seconds() < retry_interval:
                continue
            provider = _query_provider_payment(attempt)
            provider_status = provider['status'] if provider else None
            if provider_status == 'completed':
                provider_receipt = provider.get('receipt')
                order = _order_for_transaction(attempt)
                if order is not None:
                    # Pass only the provider's own receipt: the callback body
                    # is unauthenticated and was never confirmed.
                    done = _mark_payment_completed(
                        attempt,
                        order,
                        attempt.user,
                        mpesa_receipt=provider_receipt,
                        reconcile=True,
                    )
                else:
                    done = _record_refund_required(
                        attempt, None, provider_receipt, 'order_missing'
                    )
                if done:
                    reconciled += 1
                else:
                    # The provider says it was paid but nothing could be
                    # applied (duplicate, already settled): close the retry
                    # so it is not queried forever.
                    PaymentAuditLog.objects.create(
                        transaction=attempt,
                        order=attempt.order,
                        action='unverified_success_closed',
                        details={
                            'provider_status': provider_status,
                            'reason': 'not_applied',
                        },
                    )
            elif provider_status == 'failed':
                # Definitive answer: the money was not taken. Keep the audit
                # trail so this attempt is not queried forever.
                PaymentAuditLog.objects.create(
                    transaction=attempt,
                    order=attempt.order,
                    action='unverified_success_closed',
                    details={'provider_status': provider_status},
                )
            else:
                # Unknown or unreachable: record the retry so the next one is
                # spaced out.
                PaymentAuditLog.objects.create(
                    transaction=attempt,
                    order=attempt.order,
                    action='unverified_success_retry',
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
