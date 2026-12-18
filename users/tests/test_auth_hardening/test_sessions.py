"""Regression tests for the hardened authentication / 2FA flows."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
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


class TestSessionRevocation:
    def _signin(self, client, student):
        resp = client.post(
            '/api/users/auth/signin/',
            {'username_or_email': student.user.username, 'password': PASSWORD},
            content_type='application/json',
        )
        return resp.json()

    def test_refresh_rotation_updates_tracked_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(tokens['refresh'])['jti'])
        stale = timezone.now() - timedelta(days=5)
        UserSession.objects.filter(pk=session.pk).update(last_active=stale)

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 200
        new_refresh = resp.json()['refresh']
        session.refresh_from_db()
        assert session.jti == RefreshToken(new_refresh)['jti']
        # Rotation writes last_active explicitly (auto_now is bypassed by update()).
        assert session.last_active > stale

    def test_signout_blacklists_rotated_refresh_token(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        ).json()['refresh']
        rotated_jti = RefreshToken(rotated)['jti']

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': rotated},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        assert BlacklistedToken.objects.filter(token__jti=rotated_jti).exists()
        assert UserSession.objects.filter(jti=rotated_jti, is_active=True).count() == 0

    def test_signout_revokes_the_access_token_used(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        headers = {'HTTP_AUTHORIZATION': f"Bearer {tokens['access']}"}

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
            **headers,
        )

        assert resp.status_code == 200
        # The access token used for logout is dead even though it has not expired.
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_signout_without_refresh_still_revokes_the_access_token(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        headers = {'HTTP_AUTHORIZATION': f"Bearer {tokens['access']}"}

        resp = client.post(
            '/api/users/auth/logout/', content_type='application/json', **headers
        )

        assert resp.status_code == 200
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_signout_keeps_other_sessions_of_the_same_user(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': first['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )

        assert resp.status_code == 200
        # Revocation is targeted: the other session's access token still works.
        resp = client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {second['access']}",
        )
        assert resp.status_code == 200

    def test_signout_revokes_sibling_access_tokens_of_the_same_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        ).json()
        sibling_headers = {'HTTP_AUTHORIZATION': f"Bearer {rotated['access']}"}
        assert client.patch(
            '/api/users/auth/me/',
            {'first_name': 'Zed'},
            content_type='application/json',
            **sibling_headers,
        ).status_code == 200

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        # The rotated access token shares the logged-out session's sid.
        assert client.get('/api/users/auth/me/', **sibling_headers).status_code == 401
        assert client.patch(
            '/api/users/auth/me/',
            {'first_name': 'Post'},
            content_type='application/json',
            **sibling_headers,
        ).status_code == 401

    def test_signout_without_refresh_revokes_the_whole_session(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': first['refresh']},
            content_type='application/json',
        ).json()

        resp = client.post(
            '/api/users/auth/logout/',
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {first['access']}",
        )

        assert resp.status_code == 200
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {rotated['access']}",
        ).status_code == 401
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
        ).status_code == 401
        # Other sessions of the same user are still valid.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {second['access']}",
        ).status_code == 200

    def test_signout_ignores_another_accounts_refresh_token(self, client):
        student = make_student()
        other = make_student(email='other@example.com', username='otherstudent')
        tokens = self._signin(client, student)
        other_tokens = self._signin(client, other)

        resp = client.post(
            '/api/users/auth/logout/',
            {'refresh': other_tokens['refresh']},
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

        assert resp.status_code == 200
        assert not BlacklistedToken.objects.filter(
            token__jti=RefreshToken(other_tokens['refresh'])['jti']
        ).exists()
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {other_tokens['access']}",
        ).status_code == 200

    def test_signout_with_a_legacy_token_without_sid(self, client):
        student = make_student()
        # Tokens minted before ``sid`` existed carry no session claim.
        legacy = AccessToken.for_user(student.user)
        legacy['token_version'] = student.user.token_version
        headers = {'HTTP_AUTHORIZATION': f'Bearer {legacy}'}

        resp = client.post(
            '/api/users/auth/logout/', content_type='application/json', **headers
        )

        assert resp.status_code == 200
        assert client.get('/api/users/auth/me/', **headers).status_code == 401

    def test_expired_access_token_is_not_recorded(self):
        token = AccessToken()
        token.set_exp(lifetime=timedelta(seconds=-1))
        jti = token['jti']

        session_utils.revoke_access_token(token)

        assert session_utils.is_access_token_revoked(jti) is False

    def test_sub_second_access_token_is_still_recorded(self, monkeypatch):
        # simplejwt truncates ``exp`` to whole seconds, so a real 900 ms token
        # can already be expired depending on the clock fraction. Freeze the
        # clock and set a sub-second remaining lifetime to pin the rounding.
        now = timezone.now()
        monkeypatch.setattr(
            session_utils, 'timezone', SimpleNamespace(now=lambda: now)
        )
        token = AccessToken()
        token['exp'] = now.timestamp() + 0.4

        session_utils.revoke_access_token(token)

        assert session_utils.is_access_token_revoked(token['jti']) is True

    def test_list_sessions_delete_without_header_blacklists_nothing(self, client):
        student = make_student()
        refresh = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=refresh['jti'])

        resp = client.delete('/api/users/auth/sessions/', **auth_headers(student.user))

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True
        assert not BlacklistedToken.objects.filter(token__jti=refresh['jti']).exists()

    def test_list_sessions_delete_with_header_keeps_current(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        other = RefreshToken.for_user(student.user)
        UserSession.objects.create(user=student.user, jti=current['jti'])
        UserSession.objects.create(user=student.user, jti=other['jti'])

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        assert UserSession.objects.get(jti=current['jti']).is_active is True
        assert UserSession.objects.get(jti=other['jti']).is_active is False
        assert BlacklistedToken.objects.filter(token__jti=other['jti']).exists()


    def test_list_sessions_flags_the_current_one_and_hides_inactive(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        other = RefreshToken.for_user(student.user)
        inactive = RefreshToken.for_user(student.user)
        UserSession.objects.create(
            user=student.user, jti=current['jti'], ip_address='10.0.0.1'
        )
        UserSession.objects.create(user=student.user, jti=other['jti'])
        UserSession.objects.create(
            user=student.user, jti=inactive['jti'], is_active=False
        )

        resp = client.get(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        rows = resp.json()
        assert len(rows) == 2
        current_rows = [row for row in rows if row['is_current']]
        assert len(current_rows) == 1
        assert current_rows[0]['ip_address'] == '10.0.0.1'

    def test_terminate_a_specific_session_blacklists_it(self, client):
        student = make_student()
        other = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=other['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 200
        session.refresh_from_db()
        assert session.is_active is False
        assert BlacklistedToken.objects.filter(token__jti=other['jti']).exists()

    def test_cannot_terminate_the_current_session(self, client):
        student = make_student()
        current = RefreshToken.for_user(student.user)
        session = UserSession.objects.create(user=student.user, jti=current['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_X_REFRESH_TOKEN=str(current),
            **auth_headers(student.user),
        )

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True

    def test_cannot_terminate_the_current_session_by_its_access_token(self, client):
        student = make_student()
        current = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(current['refresh'])['jti'])

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        )

        assert resp.status_code == 400
        session.refresh_from_db()
        assert session.is_active is True

    def test_cannot_terminate_another_users_session(self, client):
        student = make_student()
        other_student = make_student(email='other@example.com', username='other')
        session = UserSession.objects.create(
            user=other_student.user,
            jti=RefreshToken.for_user(other_student.user)['jti'],
        )

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            **auth_headers(student.user),
        )

        assert resp.status_code == 404
        session.refresh_from_db()
        assert session.is_active is True

    def test_terminating_a_session_revokes_its_access_token(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])
        # Access tokens are tagged with the tracked session they belong to.
        assert AccessToken(victim['access'])['sid'] == str(session.id)

        resp = client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        assert resp.status_code == 200
        # The access token is stateless and unexpired, but its session is dead.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {victim['access']}",
        ).status_code == 401
        # Positive control: the caller's session is untouched.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        ).status_code == 200
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': caller['refresh']},
            content_type='application/json',
        ).status_code == 200

    def test_terminating_all_other_sessions_revokes_their_access_tokens(self, client):
        student = make_student()
        first = self._signin(client, student)
        second = self._signin(client, student)
        current = self._signin(client, student)

        resp = client.delete(
            '/api/users/auth/sessions/',
            HTTP_X_REFRESH_TOKEN=current['refresh'],
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        )

        assert resp.status_code == 200
        for tokens in (first, second):
            assert client.get(
                '/api/users/auth/me/',
                HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
            ).status_code == 401
        # Positive control: the session that requested the bulk termination lives.
        assert client.get(
            '/api/users/auth/me/',
            HTTP_AUTHORIZATION=f"Bearer {current['access']}",
        ).status_code == 200

    def test_terminated_session_cannot_refresh(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(victim['refresh'])['jti'])

        client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': victim['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401

    def test_termination_after_rotation_revokes_the_refreshed_access_token(self, client):
        student = make_student()
        victim = self._signin(client, student)
        caller = self._signin(client, student)
        rotated = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': victim['refresh']},
            content_type='application/json',
        ).json()
        session = UserSession.objects.get(jti=RefreshToken(rotated['refresh'])['jti'])

        client.delete(
            f'/api/users/auth/sessions/{session.id}/',
            HTTP_AUTHORIZATION=f"Bearer {caller['access']}",
        )

        # Both access tokens of the session (pre- and post-rotation) are dead.
        for access in (victim['access'], rotated['access']):
            assert client.get(
                '/api/users/auth/me/',
                HTTP_AUTHORIZATION=f'Bearer {access}',
            ).status_code == 401
        assert client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': rotated['refresh']},
            content_type='application/json',
        ).status_code == 401

    def test_refresh_rejects_an_inactive_session(self, client):
        student = make_student()
        tokens = self._signin(client, student)
        session = UserSession.objects.get(jti=RefreshToken(tokens['refresh'])['jti'])
        # Inactive without being blacklisted: the session check alone must refuse.
        UserSession.objects.filter(pk=session.pk).update(is_active=False)

        resp = client.post(
            '/api/users/auth/token/refresh/',
            {'refresh': tokens['refresh']},
            content_type='application/json',
        )

        assert resp.status_code == 401
