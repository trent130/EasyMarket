from urllib.parse import unquote

import pytest
from django.urls import resolve

from students.urls import serve_media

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


@pytest.fixture
def media_root(tmp_path, settings):
    """A MEDIA_ROOT named `media`, like the deployed URL prefix, with a
    public file, a private file and a file just outside the root."""
    root = tmp_path / "media"
    settings.DEBUG = True
    settings.MEDIA_ROOT = root
    _write(root, "product_images/pic.txt", b"public")
    _write(root, "private/secret.txt", b"TOP-SECRET-CONTENT")
    _write(tmp_path, "outside.txt", b"OUTSIDE-CONTENT")
    return root


def test_public_product_image_served(client, media_root):
    response = client.get("/media/product_images/pic.txt", secure=True)

    assert response.status_code == 200
    assert response["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    "url",
    [
        "/media/../media/private/secret.txt",
        "/media/./private/secret.txt",
        "/media/product_images/../private/secret.txt",
        "/media/%2e%2e/media/private/secret.txt",
        "/media/../outside.txt",
        # vuln-0004 PoC: %2F-encoded separators are unquoted only after URL
        # resolution, so the view receives a literal ../ path.
        "/media/%2e%2e%2fmedia%2fprivate%2fsecret.txt",
        "/media/%2e%2e%2foutside.txt",
    ],
)
def test_traversal_cannot_escape_public_media(client, media_root, url):
    response = client.get(url, secure=True)

    assert response.status_code == 404
    assert b"TOP-SECRET-CONTENT" not in response.content
    assert b"OUTSIDE-CONTENT" not in response.content


def test_encoded_slash_traversal_poc_is_closed(client, media_root):
    """vuln-0004: /media/%2e%2e%2fmedia%2fprivate%2f... must not serve private files.

    The request has to reach ``serve_media`` with the intact ``..`` segments
    (otherwise a 404 would prove nothing), but the private file must never be
    served, while public media keeps working and leaving MEDIA_ROOT is refused.
    """
    poc = "/media/%2e%2e%2fmedia%2fprivate%2fsecret.txt"

    # What the WSGI layer passes on: %2F is decoded after URL resolution.
    match = resolve(unquote(poc))
    assert match.func is serve_media
    assert match.kwargs["path"] == "../media/private/secret.txt"

    response = client.get(poc, secure=True)
    assert response.status_code == 404
    assert b"TOP-SECRET-CONTENT" not in response.content

    # Baseline: the direct private path is refused as well.
    assert client.get("/media/private/secret.txt", secure=True).status_code == 404

    # Control: public media is still served.
    control = client.get("/media/product_images/pic.txt", secure=True)
    assert control.status_code == 200
    assert control["X-Content-Type-Options"] == "nosniff"

    # Containment: a traversal that leaves MEDIA_ROOT is refused.
    escape = client.get("/media/%2e%2e%2foutside.txt", secure=True)
    assert escape.status_code == 404
    assert b"OUTSIDE-CONTENT" not in escape.content


def test_static_served_by_whitenoise_in_debug(client, settings):
    settings.DEBUG = True

    response = client.get("/static/admin/css/base.css")

    assert response.status_code == 200
