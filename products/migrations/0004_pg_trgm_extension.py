from django.db import migrations


def create_trigram_extension(apps, schema_editor):
    """TrigramSimilarity needs pg_trgm; it is a no-op outside PostgreSQL."""
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')


class Migration(migrations.Migration):

    dependencies = [
        ('products', '0003_product_is_draft'),
    ]

    operations = [
        migrations.RunPython(create_trigram_extension, migrations.RunPython.noop),
    ]
