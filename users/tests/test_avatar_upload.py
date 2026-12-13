import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from rest_framework.test import APIClient

from tests.factories import CustomUserFactory
from users.models import UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media_settings(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    settings.SECURE_SSL_REDIRECT = False
    return tmp_path


@pytest.fixture
def api_client():
    client = APIClient()
    client.user = CustomUserFactory()
    client.force_authenticate(user=client.user)
    return client


def _image_bytes(image_format="PNG", size=(64, 64)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color=(200, 30, 30)).save(buffer, format=image_format)
    return buffer.getvalue()


def _upload(name, content, content_type):
    return SimpleUploadedFile(name, content, content_type=content_type)


def _patch_avatar(api_client, url, upload):
    return api_client.patch(url, {"avatar": upload}, format="multipart")


def test_valid_avatar_is_reencoded_with_random_jpeg_name(api_client, settings):
    response = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("me.png", _image_bytes(), "image/png")
    )

    assert response.status_code == 200
    avatar = UserProfile.objects.get(user=api_client.user).avatar
    assert avatar.name.startswith("avatars/")
    assert avatar.name.endswith(".jpg")
    assert "me.png" not in avatar.name
    with Image.open(avatar.path) as saved:
        assert saved.format == "JPEG"


def test_html_upload_rejected(api_client):
    response = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("evil.html", b"<html>hi</html>", "text/html")
    )

    assert response.status_code == 400
    assert "avatar" in response.data


def test_oversized_upload_rejected(api_client):
    oversized = b"\x00" * (5 * 1024 * 1024 + 1)
    response = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("big.png", oversized, "image/png")
    )

    assert response.status_code == 400
    assert "avatar" in response.data


def test_huge_pixel_count_rejected_before_decode(api_client):
    buffer = io.BytesIO()
    Image.new("1", (6000, 6000)).save(buffer, format="PNG")  # 36 MP > cap

    response = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("huge.png", buffer.getvalue(), "image/png")
    )

    assert response.status_code == 400
    assert "avatar" in response.data


def test_replacing_avatar_deletes_previous_file(api_client):
    first = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("a.png", _image_bytes(), "image/png")
    )
    assert first.status_code == 200
    first_name = UserProfile.objects.get(user=api_client.user).avatar.name

    second = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("b.png", _image_bytes(), "image/png")
    )
    assert second.status_code == 200
    avatar = UserProfile.objects.get(user=api_client.user).avatar
    assert avatar.name != first_name
    assert not avatar.storage.exists(first_name)
    assert avatar.storage.exists(avatar.name)


def test_disallowed_image_format_rejected(api_client):
    response = _patch_avatar(
        api_client, "/api/users/auth/me/", _upload("pic.bmp", _image_bytes("BMP"), "image/bmp")
    )

    assert response.status_code == 400
    assert "avatar" in response.data


def test_user_settings_rejects_invalid_avatar(api_client):
    response = _patch_avatar(
        api_client, "/api/users/auth/settings/", _upload("evil.html", b"<html>", "text/html")
    )

    assert response.status_code == 400
    assert "avatar" in response.data


def test_user_settings_accepts_valid_avatar(api_client):
    response = _patch_avatar(
        api_client,
        "/api/users/auth/settings/",
        _upload("me.webp", _image_bytes("WEBP"), "image/webp"),
    )

    assert response.status_code == 200
    assert UserProfile.objects.get(user=api_client.user).avatar.name.endswith(".jpg")
