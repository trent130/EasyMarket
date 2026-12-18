import pytest

from tests.factories import StudentFactory
from users.models import CustomUser

pytestmark = pytest.mark.django_db


class TestStudentProfileAPI:
    def test_update_student_profile_requires_auth(self, client):
        resp = client.patch("/api/users/auth/student-profile/", {"bio": "Test"})
        assert resp.status_code == 401

    def test_update_student_profile_not_student(self, client):
        user = CustomUser.objects.create_user(
            email="customer@example.com", username="customer",
            first_name="Customer", password="StrongPass1!",
            user_type="customer"
        )
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.patch(
            "/api/users/auth/student-profile/",
            {"bio": "Test bio"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 404

    def test_update_student_profile_success(self, client):
        student = StudentFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(student.user)
        resp = client.put(
            "/api/users/auth/student-profile/",
            {"bio": "Updated bio", "university": "New University", "phone_number": "+254711111111"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_partial_update_student_profile(self, client):
        student = StudentFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(student.user)
        resp = client.patch(
            "/api/users/auth/student-profile/",
            {"bio": "Partial update bio"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200


class TestUserProfileAPI:
    def test_get_profile_requires_auth(self, client):
        resp = client.get("/api/users/profile/")
        assert resp.status_code == 401

    def test_get_profile_success(self, client):
        student = StudentFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(student.user)
        resp = client.get(
            "/api/users/profile/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert "user_info" in resp.json()["results"][0]

    def test_update_profile(self, client):
        student = StudentFactory()
        profile = student.user.userprofile
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(student.user)
        resp = client.patch(
            f"/api/users/profile/{profile.id}/",
            {"user": student.user.id},
            content_type="application/x-www-form-urlencoded",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
