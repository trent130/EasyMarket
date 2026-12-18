"""Regression tests for the hardened authentication / 2FA flows."""

import pytest

from tests.factories import CustomUserFactory
from users.authentication import EmailOrUsernameModelBackend
from users.models import CustomUser
from users.utils.lockout import (
    account_lockout_key,
    client_ip,
    lockout_key,
    user_lockout_key,
)

from .helpers import (
    PASSWORD,
    make_student,
)

pytestmark = pytest.mark.django_db


class TestEnumerationTiming:
    def test_missing_user_still_runs_the_password_hasher(self, monkeypatch):
        calls = []
        original = CustomUser.set_password

        def spy(self, raw_password, *args, **kwargs):
            calls.append(raw_password)
            return original(self, raw_password, *args, **kwargs)

        monkeypatch.setattr(CustomUser, 'set_password', spy)
        backend = EmailOrUsernameModelBackend()

        assert backend.authenticate(
            request=None, username='ghost@example.com', password='whatever'
        ) is None
        assert calls == ['whatever']


class TestAccountLockoutKey:
    def test_username_and_email_resolve_to_the_same_bucket(self, rf):
        make_student(email='Mixed@Example.com', username='mixeduser')
        request = rf.get('/')

        assert account_lockout_key(request, 'MIXEDUSER') == account_lockout_key(
            request, 'mixed@example.com'
        )

    def test_collision_bucket_matches_the_account_authenticate_checks(self, rf):
        import uuid

        # The email owner has the higher pk, so email-first resolution and
        # pk-order resolution disagree unless both use the same policy.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='collision@example.com',
            email='first@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='second',
            email='collision@example.com',
        )
        request = rf.get('/')

        # Email is USERNAME_FIELD, so the exact email match wins the collision
        # and the pre-auth lockout bucket follows the same row.
        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='collision@example.com', password='testpass123'
        )
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'collision@example.com') == lockout_key(
            request, f'user:{email_owner.pk}'
        )

    def test_full_authenticate_and_bucket_agree_on_collision(self, rf):
        import uuid

        from django.contrib.auth import authenticate

        # One user's username equals another user's email. The email owner has
        # the higher pk, so pk-order resolution would check the username owner
        # first while a fallback backend could still return the email owner.
        username_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='shared@example.com',
            email='usernameowner@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='emailowner',
            email='shared@example.com',
        )
        username_owner.set_password('username-pass')
        username_owner.save()
        email_owner.set_password('email-pass')
        email_owner.save()
        request = rf.get('/')

        resolved = authenticate(
            request=request, username='shared@example.com', password='email-pass'
        )
        assert resolved is not None
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'shared@example.com') == user_lockout_key(
            request, resolved.pk
        )

    def test_non_string_identifier_is_normalized_instead_of_crashing(self, rf):
        request = rf.get('/')

        assert account_lockout_key(request, 12345) == account_lockout_key(request, '12345')
        assert account_lockout_key(request, ['12345']) == account_lockout_key(
            request, "['12345']"
        )

    def test_exact_match_wins_over_case_variant(self, rf):
        import uuid

        # A case variant of the username has the lower pk; the exact email
        # spelling must still resolve to the email owner.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='bob@example.com',
            email='usernameowner@example.com',
        )
        email_owner = CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='emailowner',
            email='Bob@Example.com',
        )
        request = rf.get('/')

        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='Bob@Example.com', password='testpass123'
        )
        assert resolved is not None
        assert resolved.pk == email_owner.pk
        assert account_lockout_key(request, 'Bob@Example.com') == user_lockout_key(
            request, resolved.pk
        )

    def test_case_variant_bucket_matches_the_account_authenticate_checks(self, rf):
        import uuid

        # Identifiers that differ only by case: exact matching would check the
        # username owner while case-insensitive keying punishes the email
        # owner. Both sides must resolve the same row for every casing.
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000001'),
            username='emailowner',
            email='Bob@Example.com',
        )
        CustomUserFactory(
            id=uuid.UUID('00000000-0000-0000-0000-000000000002'),
            username='bob@example.com',
            email='usernameowner@example.com',
        )
        request = rf.get('/')

        resolved = EmailOrUsernameModelBackend().authenticate(
            request=None, username='bob@example.com', password='testpass123'
        )
        assert resolved is not None
        assert account_lockout_key(request, 'bob@example.com') == lockout_key(
            request, f'user:{resolved.pk}'
        )


class TestClientIpTrust:
    def test_default_ignores_forwarded_for(self, rf):
        request = rf.get('/', REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR='1.1.1.1')
        assert client_ip(request) == '10.0.0.1'

    def test_trusted_proxy_uses_rightmost_forwarded_hop(self, rf, settings):
        settings.TRUSTED_PROXY_COUNT = 1
        request = rf.get(
            '/', REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR='6.6.6.6, 1.1.1.1'
        )
        assert client_ip(request) == '1.1.1.1'

    def test_lockout_not_evaded_by_rotating_forwarded_for(self, client):
        student = make_student()
        for i in range(5):
            client.post(
                '/api/users/auth/signin/',
                {'username_or_email': student.user.email, 'password': 'wrong'},
                content_type='application/json',
                HTTP_X_FORWARDED_FOR=f'9.9.9.{i}',
            )

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
            HTTP_X_FORWARDED_FOR='8.8.8.8',
        )

        assert resp.status_code == 429

    def test_throttle_not_evaded_by_rotating_forwarded_for(self, client):
        for i in range(10):
            resp = client.post(
                '/api/users/auth/signin/',
                {'username_or_email': f'ghost{i}@example.com', 'password': 'x'},
                content_type='application/json',
                HTTP_X_FORWARDED_FOR=f'7.7.7.{i}',
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': 'ghost10@example.com', 'password': 'x'},
            content_type='application/json',
            HTTP_X_FORWARDED_FOR='7.7.7.99',
        )
        assert resp.status_code == 429
