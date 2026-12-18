import pytest

from tests.factories import CustomUserFactory

pytestmark = pytest.mark.django_db


class TestTwoFactorAPI:
    def test_student_profile_cannot_toggle_2fa_directly(self, client):
        user = CustomUserFactory(user_type='student')
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.patch(
            "/api/users/auth/student-profile/",
            {"two_factor_enabled": True},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.two_factor_enabled is False

    def test_enable_2fa_requires_auth(self, client):
        resp = client.post("/api/users/auth/2fa/enable/")
        assert resp.status_code == 401

    def test_enable_2fa_success(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/enable/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert "secret" in resp.json()

    def test_enable_2fa_already_enabled(self, client):
        user = CustomUserFactory(two_factor_enabled=True)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/enable/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_verify_2fa_requires_auth(self, client):
        resp = client.post("/api/users/auth/2fa/verify/", {"token": "123456"})
        assert resp.status_code == 401

    def test_verify_2fa_not_enabled(self, client):
        user = CustomUserFactory(two_factor_enabled=False)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/verify/",
            {"token": "123456", "secret": "somes3cret"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_verify_2fa_success(self, client):
        import pyotp
        secret = pyotp.random_base32()
        totp = pyotp.TOTP(secret)
        token = totp.now()
        user = CustomUserFactory(two_factor_enabled=True)
        user.set_totp_secret(secret)
        user.save()
        from rest_framework_simplejwt.tokens import AccessToken
        jwt_token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/verify/",
            {"token": token},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {jwt_token}"
        )
        assert resp.status_code == 200

    def test_verify_2fa_invalid_secret(self, client):
        user = CustomUserFactory(two_factor_enabled=True, two_factor_secret="JBSWY3DPEHPK3PXP")
        from rest_framework_simplejwt.tokens import AccessToken
        jwt_token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/verify/",
            {"token": "123456"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {jwt_token}"
        )
        assert resp.status_code == 400

    def test_verify_2fa_nondigit_token(self, client):
        user = CustomUserFactory(two_factor_enabled=True)
        from rest_framework_simplejwt.tokens import AccessToken
        jwt_token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/verify/",
            {"token": "abc123", "secret": "whatever"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {jwt_token}"
        )
        assert resp.status_code == 400

    def test_disable_2fa_requires_auth(self, client):
        resp = client.post("/api/users/auth/2fa/disable/", {})
        assert resp.status_code == 401

    def test_disable_2fa_success(self, client):
        import pyotp
        secret = pyotp.random_base32()
        user = CustomUserFactory(two_factor_enabled=True)
        user.set_totp_secret(secret)
        user.save()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/disable/",
            {"token": pyotp.TOTP(secret).now()},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_disable_2fa_requires_token(self, client):
        import pyotp
        user = CustomUserFactory(two_factor_enabled=True)
        user.set_totp_secret(pyotp.random_base32())
        user.save()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/disable/",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400
        user.refresh_from_db()
        assert user.two_factor_enabled is True

    def test_disable_2fa_not_enabled(self, client):
        user = CustomUserFactory(two_factor_enabled=False)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/users/auth/2fa/disable/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_get_2fa_status_requires_auth(self, client):
        resp = client.get("/api/users/auth/2fa/status/")
        assert resp.status_code == 401

    def test_get_2fa_status_success(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/users/auth/2fa/status/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
