"""Regression tests for the hardened authentication / 2FA flows."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
)
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from users.models import UserSession
from users.utils import sessions as session_utils

from .helpers import (
    PASSWORD,
    auth_headers,
    make_student,
)

pytestmark = pytest.mark.django_db


class TestConcurrentRefreshRedemption:
    """A refresh token is exchanged at most once, even when raced."""

    def _signin(self, client, student):
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        return resp.json()

    def test_claimed_jti_is_refused_before_the_blacklist_row_exists(self, client):
        """Closes the window between the blacklist check and its write.

        Simulates a concurrent winner that has claimed the jti but whose
        ``BlacklistedToken`` row is not committed yet: the second request
        must still be refused exactly like an already blacklisted token.
        """
        student = make_student()
        tokens = self._signin(client, student)
        old = RefreshToken(tokens['refresh'])
        assert session_utils.claim_refresh_jti(old['jti'], old['exp']) is True
        assert not BlacklistedToken.objects.filter(token__jti=old['jti']).exists()

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401
        assert resp.json()['detail'] == 'Token is blacklisted'
        # The loser minted nothing and left the tracked session untouched.
        assert not BlacklistedToken.objects.filter(token__jti=old['jti']).exists()
        assert UserSession.objects.filter(jti=old['jti'], is_active=True).exists()

    def test_claim_helper_admits_a_single_thread(self):
        workers = 8
        barrier = threading.Barrier(workers)
        exp = int(timezone.now().timestamp()) + 300
        results = []
        lock = threading.Lock()

        def claim():
            barrier.wait()
            claimed = session_utils.claim_refresh_jti('raced-jti', exp)
            with lock:
                results.append(claimed)

        threads = [threading.Thread(target=claim) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert results.count(True) == 1

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_redemptions_yield_exactly_one_token_pair(
        self, client, monkeypatch
    ):
        student = make_student()
        tokens = self._signin(client, student)
        old = RefreshToken(tokens['refresh'])
        workers = 6
        barrier = threading.Barrier(workers)
        claim = session_utils.claim_refresh_jti

        def claim_together(jti, exp):
            # Every worker reaches the single-use claim before any of them can
            # rotate; only the cache's atomic add picks a winner. (The barrier
            # also keeps the test's SQLite connections from overlapping.)
            barrier.wait(timeout=10)
            return claim(jti, exp)

        monkeypatch.setattr('users.views.tokens.claim_refresh_jti', claim_together)

        def redeem(_):
            try:
                return APIClient().post(
                    '/api/users/auth/token/refresh/',
                    {'refresh': tokens['refresh']},
                    content_type='application/json',
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            responses = list(pool.map(redeem, range(workers)))

        statuses = [resp.status_code for resp in responses]
        assert statuses.count(200) == 1
        assert statuses.count(401) == workers - 1
        for resp in responses:
            if resp.status_code == 401:
                assert resp.json()['detail'] == 'Token is blacklisted'
        winner = next(resp.json() for resp in responses if resp.status_code == 200)
        winner_jti = RefreshToken(winner['refresh'])['jti']
        assert BlacklistedToken.objects.filter(token__jti=old['jti']).exists()
        assert UserSession.objects.filter(jti=winner_jti, is_active=True).exists()
        assert not UserSession.objects.filter(jti=old['jti']).exists()


class TestTokenEndpointSessions:
    """Pairs from the primary SPA login path are tracked and revocable."""

    def _login(self, client, student):
        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )
        assert resp.status_code == 200
        return resp.json()

    def test_token_endpoint_pair_is_listed_and_revocable(self, client):
        student = make_student()
        first = self._login(client, student)
        first_jti = RefreshToken(first['refresh'])['jti']
        first_session = UserSession.objects.get(jti=first_jti)
        # Both halves of the pair are bound to the recorded session.
        assert AccessToken(first['access'])['sid'] == str(first_session.id)
        assert RefreshToken(first['refresh'])['sid'] == str(first_session.id)

        # The issued pair is recorded and shows up as the current session.
        listed = client.get(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=first['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )
        assert listed.status_code == 200
        rows = listed.json()
        assert len(rows) == 1
        assert rows[0]['is_current'] is True

        caller = self._login(client, student)
        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=caller['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        assert UserSession.objects.get(jti=first_jti).is_active is False
        assert BlacklistedToken.objects.filter(token__jti=first_jti).exists()
        # The access token is unexpired but its session is dead.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        ).status_code == 401
        refused = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': first['refresh']},
            content_type='application/json',
        )
        assert refused.status_code == 401
        # The caller's own pair keeps working.
        kept = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': caller['refresh']},
            content_type='application/json',
        )
        assert kept.status_code == 200

    def test_token_endpoint_access_token_is_rejected_after_termination(self, client):
        student = make_student()
        victim = self._login(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {victim['access']}",
        ).status_code == 401

    def test_token_endpoint_2fa_challenge_creates_no_session(self, client):
        student = make_student(enable_2fa=True)

        resp = client.post(
            '/api/users/auth/token/',
            {'email': student.user.email, 'password': PASSWORD},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['requires_2fa'] is True
        assert not UserSession.objects.filter(user=student.user).exists()

    def test_bulk_termination_revokes_untracked_refresh_tokens(self, client):
        student = make_student()
        caller = self._login(client, student)
        # A refresh token with no UserSession row must not survive either.
        untracked = RefreshToken.for_user(student.user)

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=caller['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        assert BlacklistedToken.objects.filter(token__jti=untracked['jti']).exists()
        assert not BlacklistedToken.objects.filter(
            token__jti=RefreshToken(caller['refresh'])['jti']
        ).exists()


@pytest.mark.django_db(transaction=True)
class TestWebsocketTokenRevocation:
    """The WS middleware honours the jti revocation recorded by logout.

    ``transaction=True``: the ORM call runs in the async wrapper's thread with
    its own connection, which cannot see a test wrapped in an open transaction
    (PostgreSQL), so the test data must be committed.
    """

    @staticmethod
    def _resolve_user(token):
        from asgiref.sync import async_to_sync

        from students.authentication import get_user_from_token

        return async_to_sync(get_user_from_token)(token)

    def test_revoked_access_token_is_anonymous(self):
        student = make_student()
        token = AccessToken.for_user(student.user)
        session_utils.revoke_access_token(token)

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False

    def test_live_access_token_resolves_the_user(self):
        student = make_student()
        token = AccessToken.for_user(student.user)

        resolved = self._resolve_user(str(token))

        assert resolved.pk == student.user.pk

    def test_terminated_session_token_is_anonymous(self):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])
        refresh['sid'] = str(session.pk)
        token = refresh.access_token
        session_utils.revoke_session_access(session.pk)

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False

    def test_live_session_token_resolves_the_user(self):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])
        refresh['sid'] = str(session.pk)

        resolved = self._resolve_user(str(refresh.access_token))

        assert resolved.pk == student.user.pk

    def test_sibling_access_token_of_a_revoked_session_is_anonymous(self):
        student = make_student()
        token = AccessToken.for_user(student.user)
        token['sid'] = '424242'
        session_utils.revoke_session_access(token['sid'])

        resolved = self._resolve_user(str(token))

        assert resolved.is_authenticated is False
