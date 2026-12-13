import pytest

pytestmark = pytest.mark.django_db


def _write(root, relative, content=b"data"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_public_media_served_in_debug(client, tmp_path, settings):
    settings.DEBUG = True
    settings.MEDIA_ROOT = tmp_path
    _write(tmp_path, "public.txt")

    response = client.get("/media/public.txt", secure=True)

    assert response.status_code == 200
    assert response["X-Content-Type-Options"] == "nosniff"


def test_private_media_never_served_even_in_debug(client, tmp_path, settings):
    settings.DEBUG = True
    settings.MEDIA_ROOT = tmp_path
    _write(tmp_path, "private/secret.txt", b"secret")

    response = client.get("/media/private/secret.txt", secure=True)

    assert response.status_code == 404


def test_private_media_not_bypassable_with_dot_segments(client, tmp_path, settings):
    settings.DEBUG = True
    settings.MEDIA_ROOT = tmp_path
    _write(tmp_path, "private/secret.txt", b"secret")

    for path in ("/media/./private/secret.txt", "/media//private/secret.txt"):
        response = client.get(path, secure=True)
        assert response.status_code == 404


def test_media_not_served_when_debug_disabled(client, tmp_path, settings):
    settings.DEBUG = False
    settings.MEDIA_ROOT = tmp_path
    _write(tmp_path, "public.txt")

    response = client.get("/media/public.txt", secure=True)

    assert response.status_code == 404


def test_static_served_by_whitenoise_in_debug(client, settings):
    settings.DEBUG = True

    response = client.get("/static/admin/css/base.css")

    assert response.status_code == 200
