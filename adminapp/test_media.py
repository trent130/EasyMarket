import importlib

import pytest
from django.apps import apps as django_apps
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from adminapp.models import VerificationRequest
from adminapp.serializers import VerificationRequestSerializer
from tests.factories import CustomUserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media_settings(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    settings.SECURE_SSL_REDIRECT = False
    return tmp_path


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def verification():
    return VerificationRequest.objects.create(
        user=CustomUserFactory(),
        document_type="student_id",
        document_file=SimpleUploadedFile("my passport.pdf", b"%PDF-1.4 secret"),
    )


def _download_url(verification):
    return f"/api/admin/verifications/{verification.id}/document/"


def test_document_stored_under_private_prefix_with_random_name(verification):
    name = verification.document_file.name

    assert name.startswith("private/verification_documents/")
    assert "my passport" not in name
    assert name.endswith(".pdf")
    stem = name.rsplit("/", 1)[-1].removesuffix(".pdf")
    assert len(stem) == 32


def test_private_document_not_reachable_via_media_url(client, verification, settings):
    settings.DEBUG = True

    response = client.get(f"/media/{verification.document_file.name}")

    assert response.status_code == 404


def test_anonymous_download_denied(api_client, verification):
    response = api_client.get(_download_url(verification))

    assert response.status_code in (401, 403)


def test_non_staff_download_denied(api_client, verification):
    api_client.force_authenticate(user=CustomUserFactory())

    response = api_client.get(_download_url(verification))

    assert response.status_code == 403


def test_staff_download_returns_attachment(api_client, verification):
    api_client.force_authenticate(user=CustomUserFactory(is_staff=True))

    response = api_client.get(_download_url(verification))

    assert response.status_code == 200
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Disposition"].startswith("attachment")
    assert b"".join(response.streaming_content) == b"%PDF-1.4 secret"


def test_missing_file_returns_404(api_client, verification):
    api_client.force_authenticate(user=CustomUserFactory(is_staff=True))
    verification.document_file.storage.delete(verification.document_file.name)

    response = api_client.get(_download_url(verification))

    assert response.status_code == 404


def test_data_migration_moves_legacy_documents():
    verification = VerificationRequest.objects.create(
        user=CustomUserFactory(),
        document_type="student_id",
        document_file=SimpleUploadedFile("proof.pdf", b"%PDF new"),
    )
    storage = verification.document_file.storage
    storage.delete(verification.document_file.name)
    legacy_name = storage.save(
        "verification_documents/legacy.pdf", ContentFile(b"%PDF legacy")
    )
    verification.document_file.name = legacy_name
    verification.save(update_fields=["document_file"])

    migration = importlib.import_module(
        "adminapp.migrations.0003_move_verification_documents_to_private"
    )
    migration.move_verification_documents(django_apps, None)

    verification.refresh_from_db()
    moved_name = verification.document_file.name
    assert moved_name.startswith("private/verification_documents/")
    assert moved_name.endswith(".pdf")
    assert storage.exists(moved_name)
    assert not storage.exists(legacy_name)
    with storage.open(moved_name, "rb") as moved:
        assert moved.read() == b"%PDF legacy"

    # Idempotent: running it again changes nothing.
    migration.move_verification_documents(django_apps, None)
    verification.refresh_from_db()
    assert verification.document_file.name == moved_name
    assert storage.exists(moved_name)


def test_serializer_exposes_download_url_not_media_path(verification, rf):
    request = rf.get("/")

    data = VerificationRequestSerializer(verification, context={"request": request}).data

    assert _download_url(verification) in data["document_file"]
    assert "/media/" not in data["document_file"]
