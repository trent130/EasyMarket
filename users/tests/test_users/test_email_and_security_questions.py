import pytest
from django.contrib.auth.hashers import check_password

from tests.factories import CustomUserFactory
from users.models import UserPreferences

pytestmark = pytest.mark.django_db


class TestEmailVerificationAPI:
    def test_verify_email_with_a_valid_token(self, client):
        user = CustomUserFactory(
            email_verified=False, email_verification_token="tok-123"
        )

        resp = client.post(
            "/api/users/auth/verify-email/",
            {"token": "tok-123"},
            content_type="application/json",
        )

        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.email_verified is True
        assert user.email_verification_token == ""

    def test_verify_email_requires_a_token(self, client):
        resp = client.post(
            "/api/users/auth/verify-email/", {}, content_type="application/json"
        )
        assert resp.status_code == 400

    def test_verify_email_rejects_an_unknown_token(self, client):
        resp = client.post(
            "/api/users/auth/verify-email/",
            {"token": "does-not-exist"},
            content_type="application/json",
        )
        assert resp.status_code == 400


class TestResendVerificationAPI:
    def test_resend_generates_a_token_and_sends_mail(
        self, client, jwt_client_factory, mailoutbox, settings
    ):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        user = CustomUserFactory(email_verified=False)

        resp = jwt_client_factory(user).post("/api/users/auth/resend-verification/")

        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.email_verification_token
        assert [message.to[0] for message in mailoutbox] == [user.email]

    def test_resend_when_already_verified_sends_nothing(
        self, client, jwt_client_factory, mailoutbox
    ):
        user = CustomUserFactory(email_verified=True)

        resp = jwt_client_factory(user).post("/api/users/auth/resend-verification/")

        assert resp.status_code == 200
        assert resp.json()["message"] == "Email already verified"
        assert mailoutbox == []

    def test_resend_requires_auth(self, client):
        resp = client.post("/api/users/auth/resend-verification/")
        assert resp.status_code == 401


class TestSecurityQuestionsAPI:
    def test_saved_answers_are_hashed_and_verifiable(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)

        save = client.post(
            "/api/users/auth/security-questions/",
            {"securityQuestions": [{"question": "First pet?", "answer": "Rex"}]},
            content_type="application/json",
        )

        assert save.status_code == 200
        stored = UserPreferences.objects.get(user=user).security_questions[0]
        assert stored["question"] == "First pet?"
        assert "answer" not in stored
        assert stored["answer_hash"] != "Rex"
        assert check_password("rex", stored["answer_hash"])

        good = client.post(
            "/api/users/auth/security-questions/verify/",
            {"answers": [{"answer": "REX"}]},
            content_type="application/json",
        )
        bad = client.post(
            "/api/users/auth/security-questions/verify/",
            {"answers": [{"answer": "nope"}]},
            content_type="application/json",
        )

        assert good.json() == {"verified": True}
        assert bad.json() == {"verified": False}

    def test_get_never_returns_answer_hashes(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        client.post(
            "/api/users/auth/security-questions/",
            {"securityQuestions": [{"question": "First pet?", "answer": "Rex"}]},
            content_type="application/json",
        )

        resp = client.get("/api/users/auth/security-questions/")

        assert resp.status_code == 200
        data = resp.json()
        assert data["has_security_questions"] is True
        assert all("answer_hash" not in question for question in data["questions"])

    def test_verify_requires_answers(self, client, jwt_client_factory):
        user = CustomUserFactory()
        resp = jwt_client_factory(user).post(
            "/api/users/auth/security-questions/verify/",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_verify_without_stored_questions(self, client, jwt_client_factory):
        user = CustomUserFactory()
        resp = jwt_client_factory(user).post(
            "/api/users/auth/security-questions/verify/",
            {"answers": [{"answer": "Rex"}]},
            content_type="application/json",
        )
        assert resp.status_code == 400
