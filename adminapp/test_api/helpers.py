"""API behaviour of the admin dashboard endpoints."""

from django.core.files.uploadedfile import SimpleUploadedFile

from adminapp.models import Report, VerificationRequest
from tests.factories import (
    CustomUserFactory,
)


def _verification(user=None, **kwargs):
    return VerificationRequest.objects.create(
        user=user or CustomUserFactory(),
        document_type='student_id',
        document_file=SimpleUploadedFile('doc.pdf', b'%PDF-1.4'),
        **kwargs,
    )


def _report(**kwargs):
    defaults = {
        'reporter': CustomUserFactory(),
        'report_type': 'product',
        'object_id': '1',
        'reason': 'spam',
    }
    defaults.update(kwargs)
    return Report.objects.create(**defaults)


def _ids(response):
    return [item['id'] for item in response.json()['results']]
