"""Regression tests for the hardened authentication / 2FA flows."""

import pyotp
import pytest
from django.core.cache import cache

from users import views as user_views

from .helpers import (
    PASSWORD,
    auth_headers,
    challenge_for,
    make_student,
    wrong_totp,
)

pytestmark = pytest.mark.django_db


class TestThrottlingAndLockout:
    def test_views_do_not_build_a_redis_client_at_import(self):
        assert 'redis_client' not in vars(user_views)

    def test_cache_rate_limit(self):
        for _ in range(user_views.RATE_LIMIT_MAX_REQUESTS):
            assert user_views.rate_limit('limit@example.com') is True
        assert user_views.rate_limit('limit@example.com') is False

    def test_signin_lockout_after_repeated_failures(self, client):
        student = make_student()

        for _ in range(5):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_lockout_bucket_is_shared_between_username_and_email(self, client):
        cache.clear()
        student = make_student(email='split@example.com', username='splituser')

        # Alternate the two spellings: together they must exhaust one budget.
        for i in range(5):
            identifier = student.user.username if i % 2 == 0 else student.user.email
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': identifier, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_signin_failures_lock_the_token_endpoint_for_the_same_account(self, client):
        cache.clear()
        student = make_student(email='shared@example.com', username='shareduser')

        for _ in range(5):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.username, 'password': 'wrong-password'},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_padded_email_failures_share_the_exact_email_bucket(self, client):
        cache.clear()
        student = make_student(email='padded@example.com', username='paddeduser')

        # DRF trims the field before authenticating, so the padded spelling
        # checks the same account and must spend the same attempt budget.
        for _ in range(5):
            resp = client.post(
                '/api/users/auth/signin/',
                {
                    'username_or_email': f'  {student.user.email}  ',
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_view_username_rotation_does_not_bypass_lockout(self, client):
        cache.clear()
        student = make_student(email='rotate@example.com', username='rotateuser')

        # The token endpoint authenticates on the email field. A rotating
        # extra `username` must not steer failures to a decoy bucket.
        for i in range(5):
            resp = client.post(
                '/api/users/auth/token/',
                {
                    'username': f'decoy-{i}',
                    'email': student.user.email,
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_view_email_rotation_does_not_lock_the_constant_username(self, client):
        cache.clear()
        student = make_student(email='steady@example.com', username='steadyuser')

        # Authentication uses the email; rotating it must not punish the
        # account named by the constant `username` field.
        for i in range(5):
            resp = client.post(
                '/api/users/auth/token/',
                {
                    'username': student.user.username,
                    'email': f'decoy-{i}@example.com',
                    'password': 'wrong-password',
                },
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200

    def test_challenge_failures_lock_signin_for_the_same_account(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='share2fa@example.com', username='share2fa',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)

        for _ in range(5):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_password_success_does_not_reset_challenge_failures(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='keepcount@example.com', username='keepcount',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        # A correct password is only the first factor: it must not clear the
        # shared bucket.
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        challenge = resp.json()['challenge_token']

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        # Fifth failure locked it: even the valid code is refused now.
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_token_success_does_not_reset_challenge_failures(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='keepcount2@example.com', username='keepcount2',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        challenge = resp.json()['challenge_token']

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_challenge_clears_failures_only_after_it_is_consumed(self, client, monkeypatch):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='order@example.com', username='orderuser',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        # Simulate losing the single-use race: the code verifies but the
        # challenge cannot be claimed.
        with monkeypatch.context() as m:
            m.setattr('users.views.two_factor.consume_challenge_token', lambda jti: False)
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
                content_type='application/json',
            )
        assert resp.status_code == 401
        assert resp.json()['error'] == 'Challenge already used'

        # The four earlier failures survived: the fifth one locks the account.
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': wrong_totp(secret)},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_challenge_success_clears_the_shared_bucket(self, client):
        cache.clear()
        secret = pyotp.random_base32()
        student = make_student(
            email='cleared@example.com', username='cleareduser',
            enable_2fa=True, secret=secret,
        )
        challenge = challenge_for(client, student)
        for _ in range(4):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': challenge, 'token': wrong_totp(secret)},
                content_type='application/json',
            )
            assert resp.status_code == 401

        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': challenge, 'token': pyotp.TOTP(secret).now()},
            content_type='application/json',
        )
        assert resp.status_code == 200

        # Count restarted at 1, so this is a 400, not a lockout. A second
        # failure must also be a 400: if the bucket had not been cleared, the
        # first one would have locked it and this one would be 429.
        for _ in range(2):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong-password'},
                content_type='application/json',
            )
            assert resp.status_code == 400

    def test_password_success_clears_when_2fa_is_disabled(self, client):
        cache.clear()
        student = make_student(email='clear@example.com', username='clearuser')
        for _ in range(4):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.username, 'password': 'wrong-password'},
                content_type='application/json',
            )

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200

        # Count restarted at 1, so this is a 400, not a lockout.
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': 'wrong-password'},
            content_type='application/json',
        )
        assert resp.status_code == 400

    def test_signin_is_throttled_per_ip(self, client):
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_forgot_password_throttled(self, client):
        for _ in range(5):
            resp = client.post(
                '/api/users/auth/forgot-password/',
                {'email': 'nobody@example.com'},
                content_type='application/json',
            )
            assert resp.status_code == 200
        resp = client.post(
            '/api/users/auth/forgot-password/',
            {'email': 'nobody@example.com'},
            content_type='application/json',
        )
        assert resp.status_code == 429

    def test_signin_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_signup_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for _ in range(10):
            resp = client.post(
                '/api/users/auth/signup/',
                {},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 400
        resp = client.post(
            '/api/users/auth/signup/',
            {},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_forgot_password_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(5):
            resp = client.post(
                '/api/users/auth/forgot-password/',
                {'email': f'ghost{i}@example.com'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 200
        resp = client.post(
            '/api/users/auth/forgot-password/',
            {'email': 'ghost5@example.com'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_two_factor_challenge_throttle_applies_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/2fa/challenge/',
                {'challenge_token': f'not-a-challenge-{i}', 'token': '123456'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/2fa/challenge/',
            {'challenge_token': 'not-a-challenge-10', 'token': '123456'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429

    def test_token_endpoint_still_throttles_with_valid_jwt(self, client):
        student = make_student()
        headers = auth_headers(student.user)
        for i in range(10):
            resp = client.post(
                '/api/users/auth/token/',
                {'email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                **headers,
            )
            assert resp.status_code == 401
        resp = client.post(
            '/api/users/auth/token/',
            {'email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            **headers,
        )
        assert resp.status_code == 429
