"""Session 2FA gate for the Django admin and the /api/admin/web/ pages."""
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest

from tests.factories import CustomUserFactory
from users.middlewares.two_factor_session import TWO_FACTOR_SESSION_KEY

pytestmark = pytest.mark.django_db

CHALLENGE_URL = '/2fa/challenge/'


def make_user(enable_2fa=False):
    """Staff user, optionally with 2FA enabled; returns (user, secret)."""
    user = CustomUserFactory(is_staff=True)
    secret = None
    if enable_2fa:
        secret = pyotp.random_base32()
        user.set_totp_secret(secret)
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_secret', 'two_factor_enabled'])
    return user, secret


def wrong_totp(secret):
    totp = pyotp.TOTP(secret)
    candidate = '000000'
    while totp.verify(candidate, valid_window=1):
        candidate = f'{int(candidate) + 1:06d}'
    return candidate


def assert_challenge_redirect(response, next_url):
    assert response.status_code == 302
    parsed = urlparse(response.url)
    assert parsed.path == CHALLENGE_URL
    assert parse_qs(parsed.query)['next'] == [next_url]


def test_2fa_session_user_is_redirected_from_protected_surfaces(client):
    user, _ = make_user(enable_2fa=True)
    client.force_login(user)

    assert_challenge_redirect(client.get('/admin/'), '/admin/')
    assert_challenge_redirect(
        client.get('/api/admin/web/users/'), '/api/admin/web/users/'
    )
    # The challenge itself must stay reachable, otherwise the gate loops.
    assert client.get(CHALLENGE_URL).status_code == 200


def test_wrong_code_keeps_user_blocked(client):
    user, secret = make_user(enable_2fa=True)
    client.force_login(user)

    response = client.post(
        CHALLENGE_URL, {'code': wrong_totp(secret), 'next': '/admin/'}
    )
    assert response.status_code == 200
    assert 'Invalid authentication code.' in response.content.decode()
    assert TWO_FACTOR_SESSION_KEY not in client.session
    assert_challenge_redirect(client.get('/admin/'), '/admin/')


def test_correct_totp_unlocks_admin_and_html_admin(client):
    user, secret = make_user(enable_2fa=True)
    client.force_login(user)

    response = client.post(
        CHALLENGE_URL, {'code': pyotp.TOTP(secret).now(), 'next': '/admin/'}
    )
    assert response.status_code == 302
    assert response.url == '/admin/'
    assert client.session[TWO_FACTOR_SESSION_KEY] == str(user.pk)

    assert client.get('/admin/').status_code == 200
    assert client.get('/api/admin/web/users/').status_code == 200


def test_backup_code_unlocks_admin(client):
    user, _ = make_user(enable_2fa=True)
    codes = user.generate_backup_codes()
    client.force_login(user)

    response = client.post(
        CHALLENGE_URL, {'code': codes[0], 'next': '/admin/'}
    )
    assert response.status_code == 302
    assert response.url == '/admin/'
    assert client.get('/admin/').status_code == 200


def test_user_without_2fa_is_unaffected(client):
    user, _ = make_user(enable_2fa=False)
    client.force_login(user)

    assert client.get('/admin/').status_code == 200
    assert client.get('/api/admin/web/users/').status_code == 200


def test_marker_is_bound_to_the_user_id(client):
    first, _ = make_user(enable_2fa=True)
    second, _ = make_user(enable_2fa=True)
    client.force_login(second)

    session = client.session
    session[TWO_FACTOR_SESSION_KEY] = str(first.pk)
    session.save()
    assert_challenge_redirect(client.get('/admin/'), '/admin/')

    session = client.session
    session[TWO_FACTOR_SESSION_KEY] = str(second.pk)
    session.save()
    assert client.get('/admin/').status_code == 200


def test_logout_clears_the_marker(client):
    user, secret = make_user(enable_2fa=True)
    client.force_login(user)
    client.post(CHALLENGE_URL, {'code': pyotp.TOTP(secret).now(), 'next': '/admin/'})
    assert TWO_FACTOR_SESSION_KEY in client.session

    response = client.post('/admin/logout/')
    assert response.status_code == 200
    assert TWO_FACTOR_SESSION_KEY not in client.session


def test_login_page_is_not_gated(client):
    user, _ = make_user(enable_2fa=True)
    client.force_login(user)

    # Django's admin login view redirects an authenticated staff user to the
    # admin index; our middleware must not turn that into a challenge redirect.
    response = client.get('/admin/login/')
    assert response.status_code == 302
    assert response.url == '/admin/'


def test_external_next_is_not_followed(client):
    user, secret = make_user(enable_2fa=True)
    client.force_login(user)

    response = client.post(
        CHALLENGE_URL, {'code': pyotp.TOTP(secret).now(), 'next': 'https://evil.example/'}
    )
    assert response.status_code == 302
    assert response.url == '/admin/'


def test_replayed_totp_is_rejected(client):
    user, secret = make_user(enable_2fa=True)
    code = pyotp.TOTP(secret).now()
    client.force_login(user)
    assert client.post(
        CHALLENGE_URL, {'code': code, 'next': '/admin/'}
    ).status_code == 302

    session = client.session
    del session[TWO_FACTOR_SESSION_KEY]
    session.save()
    response = client.post(CHALLENGE_URL, {'code': code, 'next': '/admin/'})
    assert response.status_code == 200
    assert TWO_FACTOR_SESSION_KEY not in client.session


def test_repeated_wrong_codes_lock_the_challenge(client):
    user, secret = make_user(enable_2fa=True)
    client.force_login(user)
    wrong = wrong_totp(secret)
    for _ in range(5):
        client.post(CHALLENGE_URL, {'code': wrong, 'next': '/admin/'})

    response = client.post(
        CHALLENGE_URL, {'code': pyotp.TOTP(secret).now(), 'next': '/admin/'}
    )
    assert response.status_code == 200
    assert 'Too many failed attempts' in response.content.decode()
    assert_challenge_redirect(client.get('/admin/'), '/admin/')
