from django.db import migrations


def promote_superusers(apps, schema_editor):
    """Give existing superusers the admin role and clean up empty Student rows.

    A Student profile is removed only when it has no related data (products,
    orders or conversations). Profiles that still own data are kept and
    reported, so nothing is silently orphaned.
    """
    CustomUser = apps.get_model('users', 'CustomUser')
    Student = apps.get_model('users', 'Student')
    Product = apps.get_model('products', 'Product')
    Order = apps.get_model('orders', 'Order')
    Conversation = apps.get_model('chat', 'Conversation')

    promoted = 0
    removed = 0
    kept = []

    for user in CustomUser.objects.filter(is_superuser=True):
        if user.user_type != 'admin':
            user.user_type = 'admin'
            user.save(update_fields=['user_type'])
            promoted += 1

        student = Student.objects.filter(user_id=user.pk).first()
        if student is None:
            continue

        has_related_data = (
            Product.objects.filter(student_id=student.pk).exists()
            or Order.objects.filter(user_id=user.pk).exists()
            or Conversation.objects.filter(participants__id=user.pk).exists()
        )
        if has_related_data:
            kept.append(user.email)
        else:
            student.delete()
            removed += 1

    if promoted or removed or kept:
        print(
            f'  Promoted {promoted} superuser(s) to admin; removed {removed} '
            f'empty Student profile(s); kept {len(kept)} Student profile(s) '
            f'with related data.'
        )
        for email in kept:
            print(f'    kept Student profile for {email} (has related data)')


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0007_harden_two_factor_auth'),
        ('orders', '0006_order_stock_reserved'),
        ('chat', '0001_initial'),
        ('products', '0003_product_is_draft'),
    ]

    operations = [
        migrations.RunPython(promote_superusers, migrations.RunPython.noop),
    ]
