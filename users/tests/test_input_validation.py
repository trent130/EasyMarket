"""Regression tests for input validation on auth write endpoints (WI-4)."""
import pytest
from rest_framework_simplejwt.tokens import AccessToken

from users.models import CustomUser, UserPreferences

pytestmark = pytest.mark.django_db

STRONG_PASSWORD = 'StrongPass1!'


def make_user(email='user@example.com', username='user', first_name='First'):
    return CustomUser.objects.create_user(
        email=email, username=username, first_name=first_name,
        password=STRONG_PASSWORD, user_type='customer',
    )


def auth_headers(user):
    token = AccessToken.for_user(user)
    token['token_version'] = user.token_version
    token['2fa'] = False
    return {'HTTP_AUTHORIZATION': f'Bearer {token}'}


def signup_payload(email, username='newuser'):
    return {
        'username': username,
        'email': email,
        'first_name': 'New',
        'last_name': 'User',
        'password': STRONG_PASSWORD,
        'password_confirm': STRONG_PASSWORD,
    }


# --- B6: token endpoint rejects non-object bodies ---------------------------

class TestTokenEndpointNonObjectBody:
    @pytest.mark.parametrize('body', [[], ['email', 'password'], 'not-an-object'])
    def test_non_object_body_is_400(self, client, body):
        resp = client.post(
            '/api/users/auth/token/', body, content_type='application/json'
        )
        assert resp.status_code == 400


# --- B7/B8: PATCH /auth/me/ validates user fields ---------------------------

class TestCurrentUserPatchValidation:
    def _patch(self, client, user, payload):
        return client.patch(
            '/api/users/auth/me/',
            payload,
            content_type='application/json',
            **auth_headers(user),
        )

    def test_existing_username_is_400_not_500(self, client):
        user = make_user()
        make_user(email='taken@example.com', username='taken')

        resp = self._patch(client, user, {'username': 'taken'})

        assert resp.status_code == 400
        user.refresh_from_db()
        assert user.username == 'user'

    def test_empty_username_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'username': ''})

        assert resp.status_code == 400
        user.refresh_from_db()
        assert user.username == 'user'

    def test_too_long_username_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'username': 'u' * 51})

        assert resp.status_code == 400

    def test_own_username_is_allowed(self, client):
        user = make_user()

        resp = self._patch(client, user, {'username': 'user'})

        assert resp.status_code == 200

    def test_huge_first_name_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'first_name': 'F' * 100000})

        assert resp.status_code == 400
        user.refresh_from_db()
        assert user.first_name == 'First'

    def test_too_long_last_name_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'last_name': 'L' * 51})

        assert resp.status_code == 400

    def test_valid_update_is_persisted(self, client):
        user = make_user()

        resp = self._patch(
            client, user,
            {'username': 'renamed', 'first_name': 'New', 'last_name': 'Name'},
        )

        assert resp.status_code == 200
        user.refresh_from_db()
        assert (user.username, user.first_name, user.last_name) == ('renamed', 'New', 'Name')


# --- B8: PATCH /auth/settings/ validates preference strings -----------------

class TestUserSettingsPatchValidation:
    def _patch(self, client, user, payload):
        return client.patch(
            '/api/users/auth/settings/',
            payload,
            content_type='application/json',
            **auth_headers(user),
        )

    def test_huge_language_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'language': 'l' * 100000})

        assert resp.status_code == 400
        assert UserPreferences.objects.get(user=user).language == 'en'

    def test_object_currency_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'currency': {'code': 'USD'}})

        assert resp.status_code == 400
        assert UserPreferences.objects.get(user=user).currency == 'KES'

    def test_too_long_timezone_is_400(self, client):
        user = make_user()

        resp = self._patch(client, user, {'timezone': 'z' * 51})

        assert resp.status_code == 400

    def test_valid_values_are_stored(self, client):
        user = make_user()

        resp = self._patch(
            client, user,
            {'language': 'sw', 'currency': 'USD', 'timezone': 'UTC'},
        )

        assert resp.status_code == 200
        prefs = UserPreferences.objects.get(user=user)
        assert (prefs.language, prefs.currency, prefs.timezone) == ('sw', 'USD', 'UTC')

    def test_boolean_strings_keep_working(self, client):
        user = make_user()

        resp = self._patch(client, user, {'dark_mode': 'true'})

        assert resp.status_code == 200
        assert UserPreferences.objects.get(user=user).dark_mode is True

    def test_false_string_is_stored_as_false(self, client):
        user = make_user()

        resp = self._patch(client, user, {'dark_mode': 'false'})

        assert resp.status_code == 200
        assert UserPreferences.objects.get(user=user).dark_mode is False

    def test_real_booleans_are_stored(self, client):
        user = make_user()

        resp = self._patch(
            client, user, {'dark_mode': True, 'email_notifications': False}
        )

        assert resp.status_code == 200
        prefs = UserPreferences.objects.get(user=user)
        assert prefs.dark_mode is True
        assert prefs.email_notifications is False

    @pytest.mark.parametrize('payload', [
        {'dark_mode': [1, 2]},
        {'email_notifications': {'a': 1}},
        {'dark_mode': None},
    ])
    def test_non_boolean_values_are_400(self, client, payload):
        user = make_user()

        resp = self._patch(client, user, payload)

        assert resp.status_code == 400
        prefs = UserPreferences.objects.get(user=user)
        assert prefs.dark_mode is False
        assert prefs.email_notifications is True


# --- S3: signup email normalization, case-insensitive duplicates, throttle --

class TestSignUpEmailHandling:
    def test_email_is_stored_lowercase(self, client):
        resp = client.post(
            '/api/users/auth/signup/',
            signup_payload('New.User@Example.COM'),
            content_type='application/json',
        )

        assert resp.status_code == 201
        assert CustomUser.objects.filter(email='new.user@example.com').exists()

    def test_case_insensitive_duplicate_is_400(self, client):
        make_user(email='probe_student@test.local', username='probe')

        resp = client.post(
            '/api/users/auth/signup/',
            signup_payload('PROBE_STUDENT@TEST.LOCAL', username='probe2'),
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert CustomUser.objects.filter(
            email__iexact='probe_student@test.local'
        ).count() == 1


class TestSignUpThrottle:
    def test_signup_is_throttled_per_ip(self, client):
        for _ in range(10):
            resp = client.post(
                '/api/users/auth/signup/', {}, content_type='application/json'
            )
            assert resp.status_code == 400

        resp = client.post(
            '/api/users/auth/signup/', {}, content_type='application/json'
        )
        assert resp.status_code == 429
