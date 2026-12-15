"""Regression tests for 2FA enrolment revocation and global claim enforcement.

Two gaps are covered:

1. ``verify_2fa`` must revoke every session issued before enrolment - access
   tokens through the ``token_version`` bump, refresh tokens by blacklisting -
   and return the only surviving pair.
2. The ``2fa`` claim is enforced by the authentication class itself (so a
   viewset that overrides ``permission_classes`` cannot opt out of it) *and*
   by the permission lists of the viewsets that used to declare
   ``IsAuthenticated`` only. Each layer is pinned by a test that bypasses or
   reverts the other, while the management/challenge endpoints stay reachable
   during login.
"""
import pyotp
import pytest
from django.core.cache import caches
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from users.authentication import TokenVersionJWTAuthentication
from users.models import CustomUser, Student, UserSession

pytestmark = pytest.mark.django_db

PASSWORD = 'StrongPass1!'

# One representative endpoint per viewset that used to replace the global
# permission list with IsAuthenticated only. These carry TwoFactorVerified
# now, so both enforcement layers protect them.
BUSINESS_ENDPOINTS = [
    ('cart', '/api/marketplace/cart/'),
    ('wishlist', '/api/marketplace/wishlist/'),
    ('reviews', '/api/marketplace/reviews/'),
    ('chat', '/api/chat/conversations/'),
    ('calendar', '/api/calendar/events/'),
    ('product-management', '/api/products/products/my-products/'),
]

# Endpoints whose views override permission_classes without TwoFactorVerified:
# only the authentication-layer check can refuse a 2fa:false token there.
AUTH_LAYER_ONLY_ENDPOINTS = [
    ('sessions', '/api/users/auth/sessions/'),
    ('textbooks', '/api/marketplace/textbooks/'),
]


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


def make_student(email='student@example.com', username='student'):
    user = CustomUser.objects.create_user(
        email=email, username=username, first_name='Stu', password=PASSWORD,
        user_type='student',
    )
    return Student.objects.get(user=user)


def make_student_with_2fa(secret=None):
    student = make_student()
    student.user.set_totp_secret(secret or pyotp.random_base32())
    student.user.two_factor_enabled = True
    student.user.save(update_fields=['two_factor_secret', 'two_factor_enabled'])
    return student


def access_for(user, two_factor):
    token = AccessToken.for_user(user)
    token['token_version'] = user.token_version
    token['2fa'] = two_factor
    return str(token)


def bearer(token):
    return {'HTTP_AUTHORIZATION': f'Bearer {token}'}


def signin(client, student):
    resp = client.post(
        '/api/users/auth/signin/',
        {'username_or_email': student.user.username, 'password': PASSWORD},
        content_type='application/json',
    )
    assert resp.status_code == 200
    return resp.json()


class TestEnrolmentRevokesOlderSessions:
    def test_verify_2fa_revokes_pre_enrolment_tokens_and_returns_working_pair(self, client):
        student = make_student()
        tokens = signin(client, student)
        old_access, old_refresh = tokens['access'], tokens['refresh']
        old_jti = RefreshToken(old_refresh)['jti']

        enable = client.post('/api/users/auth/2fa/enable/', **bearer(old_access))
        assert enable.status_code == 200
        secret = enable.json()['secret']

        verify = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **bearer(old_access),
        )
        assert verify.status_code == 200
        new_tokens = verify.json()

        student.user.refresh_from_db()
        assert student.user.token_version == 1

        # Every pre-enrolment session is gone: the old access token is
        # invalidated by the token_version bump and the old refresh token is
        # blacklisted, so it cannot mint a fresh 2fa:false access token.
        assert client.get('/api/users/auth/me/', **bearer(old_access)).status_code == 401
        for _, url in BUSINESS_ENDPOINTS:
            assert client.get(url, **bearer(old_access)).status_code == 401, url
        assert BlacklistedToken.objects.filter(token__jti=old_jti).exists()
        refreshed = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': old_refresh},
            content_type='application/json',
        )
        assert refreshed.status_code == 401

        # The pair returned by verify is the only surviving one.
        new_access = AccessToken(new_tokens['access'])
        assert new_access['2fa'] is True
        assert new_access['token_version'] == student.user.token_version
        assert client.get('/api/users/auth/me/', **bearer(new_tokens['access'])).status_code == 200
        new_jti = RefreshToken(new_tokens['refresh'])['jti']
        assert not BlacklistedToken.objects.filter(token__jti=new_jti).exists()
        active = UserSession.objects.filter(user=student.user, is_active=True)
        assert [session.jti for session in active] == [new_jti]


class TestClaimEnforcedGlobally:
    @pytest.mark.parametrize(
        'url', [url for _, url in BUSINESS_ENDPOINTS], ids=[name for name, _ in BUSINESS_ENDPOINTS]
    )
    def test_2fa_false_token_is_refused_on_business_endpoints(self, client, url):
        student = make_student_with_2fa()

        refused = client.get(url, **bearer(access_for(student.user, two_factor=False)))
        assert refused.status_code == 403
        assert refused.json()['code'] == '2FA_REQUIRED'

        # Positive control: the same endpoint accepts a 2FA-verified token.
        allowed = client.get(url, **bearer(access_for(student.user, two_factor=True)))
        assert allowed.status_code == 200

    @pytest.mark.parametrize(
        'url',
        [url for _, url in AUTH_LAYER_ONLY_ENDPOINTS],
        ids=[name for name, _ in AUTH_LAYER_ONLY_ENDPOINTS],
    )
    def test_authentication_layer_refuses_claim_without_view_permission(self, client, url):
        # These views override permission_classes without TwoFactorVerified,
        # so a 403 here can only come from TokenVersionJWTAuthentication.
        student = make_student_with_2fa()

        refused = client.get(url, **bearer(access_for(student.user, two_factor=False)))
        assert refused.status_code == 403
        assert refused.json()['code'] == '2FA_REQUIRED'

        allowed = client.get(url, **bearer(access_for(student.user, two_factor=True)))
        assert allowed.status_code == 200

    @pytest.mark.parametrize(
        'url', [url for _, url in BUSINESS_ENDPOINTS], ids=[name for name, _ in BUSINESS_ENDPOINTS]
    )
    def test_view_permissions_refuse_claim_without_authentication_layer(
        self, client, monkeypatch, url
    ):
        # Bypass the authentication-layer check so a 403 can only come from
        # the viewsets' own permission lists.
        monkeypatch.setattr(
            TokenVersionJWTAuthentication, 'authenticate', JWTAuthentication.authenticate
        )
        student = make_student_with_2fa()

        refused = client.get(url, **bearer(access_for(student.user, two_factor=False)))
        assert refused.status_code == 403
        assert refused.json()['code'] == '2FA_REQUIRED'

        allowed = client.get(url, **bearer(access_for(student.user, two_factor=True)))
        assert allowed.status_code == 200


class TestChallengeFlowStaysReachable:
    def test_pre_verification_token_can_still_finish_login(self, client):
        secret = pyotp.random_base32()
        student = make_student_with_2fa(secret)
        pre_verification = access_for(student.user, two_factor=False)

        # Management endpoints remain reachable with a pre-verification token.
        status_resp = client.get('/api/users/auth/2fa/status/', **bearer(pre_verification))
        assert status_resp.status_code == 200

        verify = client.post(
            '/api/users/auth/2fa/verify/',
            {'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **bearer(pre_verification),
        )
        assert verify.status_code == 200

        # Clear the TOTP replay guard so the challenge can use the same code.
        caches['security'].clear()

        challenge = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        ).json()['challenge_token']

        solved = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
            **bearer(pre_verification),
        )
        assert solved.status_code == 200
        solved_access = solved.json()['access']
        assert AccessToken(solved_access)['2fa'] is True
        assert client.get('/api/users/auth/me/', **bearer(solved_access)).status_code == 200
