from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payment', '0009_transaction_refunded_amount'),
    ]

    operations = [
        migrations.AddField(
            model_name='transaction',
            name='reversal_originator_conversation_id',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
    ]
