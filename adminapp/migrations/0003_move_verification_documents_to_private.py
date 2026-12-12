import uuid
from pathlib import Path

from django.conf import settings
from django.db import migrations


def move_verification_documents(apps, schema_editor):
    """Move legacy public verification documents under the private prefix.

    Idempotent: rows already stored under the private prefix (or whose file
    is missing) are left untouched, so this is safe to run on every deploy.
    """
    VerificationRequest = apps.get_model('adminapp', 'VerificationRequest')
    storage = VerificationRequest._meta.get_field('document_file').storage
    private_prefix = f"{settings.MEDIA_PRIVATE_PREFIX}/verification_documents/"
    legacy_prefix = "verification_documents/"

    for verification in VerificationRequest.objects.exclude(document_file='').iterator():
        name = verification.document_file.name
        if not name or name.startswith(private_prefix):
            continue
        if not name.startswith(legacy_prefix) or not storage.exists(name):
            continue

        extension = Path(name).suffix.lower()
        new_name = f"{private_prefix}{uuid.uuid4().hex}{extension}"
        with storage.open(name, 'rb') as source:
            saved_name = storage.save(new_name, source)
        verification.document_file.name = saved_name
        verification.save(update_fields=['document_file'])
        storage.delete(name)


class Migration(migrations.Migration):

    dependencies = [
        ('adminapp', '0002_alter_verificationrequest_document_file'),
    ]

    operations = [
        migrations.RunPython(move_verification_documents, migrations.RunPython.noop),
    ]
