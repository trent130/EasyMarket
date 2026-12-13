"""Backfill ``Order.stock_reserved`` for orders that already hold a reservation.

Before the flag existed, every order reserved stock at creation and only
released it on cancellation, so open orders with items are holding units
right now. Marking them lets the release path run exactly once for them.
"""

from django.db import migrations

CLOSED_STATUSES = ['canceled', 'refunded', 'returned']


def backfill_stock_reserved(apps, schema_editor):
    Order = apps.get_model('orders', 'Order')
    order_ids = list(
        Order.objects.filter(stock_reserved=False)
        .exclude(status__in=CLOSED_STATUSES)
        .filter(items__isnull=False)
        .values_list('id', flat=True)
    )
    Order.objects.filter(id__in=order_ids).update(stock_reserved=True)


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0006_order_stock_reserved'),
    ]

    operations = [
        # Reversing would clear flags set by real reservations, so it is a
        # no-op: the column itself is dropped by reversing 0006.
        migrations.RunPython(
            backfill_stock_reserved,
            migrations.RunPython.noop,
        ),
    ]
