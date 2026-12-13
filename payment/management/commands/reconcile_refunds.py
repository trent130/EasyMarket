"""Reconcile refund claims stuck in ``refund_pending``.

A reversal whose result never arrived (Daraja timeout, lost callback, crash
after the claim was saved) leaves the claim locked forever, and the refund
endpoint then refuses to retry it. Run this periodically, or for a single
claim:

    python manage.py reconcile_refunds
    python manage.py reconcile_refunds --transaction <transaction_id>

It queries Daraja with the saved ConversationID (falling back to the stored
M-Pesa receipt). A definitive answer finalises (reversed) or reopens
(rejected) the claim; an inconclusive answer is audited and the claim is
kept, because issuing a second reversal for the same money would be worse
than a stuck claim.

When the provider answer cannot settle it, an operator who has checked the
Daraja portal can settle the claim explicitly:

    python manage.py reconcile_refunds --transaction <id> --resolve rejected --reason "..."
    python manage.py reconcile_refunds --transaction <id> --resolve reversed --reason "..."
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from payment.models import PaymentAuditLog, Transaction
from payment.views import _query_reversal_status, _reconcile_refund

DEFAULT_AGE_SECONDS = 60 * 60


class Command(BaseCommand):
    help = (
        'Query Daraja for refund claims stuck in refund_pending and '
        'finalise or reopen them (or resolve one explicitly).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--transaction',
            default=None,
            help='Internal transaction id of one refund_pending claim.',
        )
        parser.add_argument(
            '--older-than',
            type=int,
            default=DEFAULT_AGE_SECONDS,
            help=(
                'Only claims not updated for this many seconds '
                '(default: %(default)s). Ignored with --transaction.'
            ),
        )
        parser.add_argument(
            '--resolve',
            choices=['reversed', 'rejected'],
            default=None,
            help='Settle the claim explicitly instead of querying Daraja.',
        )
        parser.add_argument(
            '--reason',
            default='',
            help='Reason recorded with --resolve.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='List the claims that would be reconciled.',
        )

    def handle(self, *args, **options):
        if options['resolve'] and not options['transaction']:
            # Resolving is a money decision based on evidence checked
            # elsewhere: never apply one outcome to every stale claim.
            raise CommandError('--resolve requires --transaction.')
        claims = Transaction.objects.filter(status='refund_pending')
        if options['transaction']:
            claims = claims.filter(transaction_id=options['transaction'])
            if not claims.exists():
                raise CommandError(
                    'No refund_pending transaction with that id.'
                )
        else:
            cutoff = timezone.now() - timedelta(seconds=options['older_than'])
            claims = claims.filter(updated_at__lt=cutoff)
        if not claims.exists():
            self.stdout.write('No refund claims to reconcile.')
            return

        for claim in claims.iterator():
            label = claim.transaction_id
            if options['dry_run']:
                self.stdout.write(
                    f'Would reconcile {label} '
                    f'(receipt={claim.mpesa_receipt or "-"}, '
                    f'conversation={claim.reversal_conversation_id or "-"}).'
                )
                continue
            if options['resolve']:
                outcome = options['resolve']
                changed = _reconcile_refund(
                    claim,
                    outcome,
                    source='manual',
                    reason=options['reason'],
                    details={'refund_amount': str(claim.refund_amount)},
                )
            else:
                outcome, provider_result = _query_reversal_status(claim)
                if outcome in {'reversed', 'rejected'}:
                    changed = _reconcile_refund(
                        claim,
                        outcome,
                        source='provider_query',
                        details={
                            'provider_status': provider_result.get('status'),
                            'provider_message': provider_result.get('message'),
                            'provider_conversation_id': provider_result.get(
                                'conversation_id'
                            ),
                        },
                    )
                else:
                    # Daraja accepted the query (or was unreachable) but did
                    # not settle it: keep the claim and leave a trace.
                    PaymentAuditLog.objects.create(
                        transaction=claim,
                        order=claim.order,
                        action='refund_reconcile_pending',
                        details={
                            'provider_status': (
                                provider_result or {}
                            ).get('status'),
                            'provider_message': (
                                provider_result or {}
                            ).get('message'),
                        },
                    )
                    changed = False
            if changed:
                self.stdout.write(self.style.SUCCESS(
                    f'Reconciled {label} as {outcome}.'
                ))
            else:
                self.stdout.write(self.style.WARNING(
                    f'Could not reconcile {label}; claim kept for a later run.'
                ))
