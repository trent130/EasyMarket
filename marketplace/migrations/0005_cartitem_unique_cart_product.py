"""One cart line per (cart, product).

Duplicate lines are merged (quantities summed) before the constraint is
added, so the migration cannot fail on existing data.
"""

from django.db import migrations, models


def merge_duplicate_cart_items(apps, schema_editor):
    CartItem = apps.get_model('marketplace', 'CartItem')
    duplicates = list(
        CartItem.objects.values('cart_id', 'product_id')
        .annotate(line_count=models.Count('id'))
        .filter(line_count__gt=1)
    )
    for group in duplicates:
        items = CartItem.objects.filter(
            cart_id=group['cart_id'],
            product_id=group['product_id'],
        ).order_by('id')
        keeper = items.first()
        extra_ids = list(items[1:].values_list('id', flat=True))
        keeper.quantity += (
            CartItem.objects.filter(id__in=extra_ids)
            .aggregate(total=models.Sum('quantity'))['total']
            or 0
        )
        keeper.save(update_fields=['quantity'])
        CartItem.objects.filter(id__in=extra_ids).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('marketplace', '0004_auto_20250602_0422'),
    ]

    operations = [
        migrations.RunPython(
            merge_duplicate_cart_items,
            migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name='cartitem',
            constraint=models.UniqueConstraint(
                fields=('cart', 'product'),
                name='uniq_cartitem_cart_product',
            ),
        ),
    ]
