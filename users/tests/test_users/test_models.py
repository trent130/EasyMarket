import pytest

from users.models import CustomUser, Student, UserProfile

pytestmark = pytest.mark.django_db


class TestCustomUserManager:
    def test_create_user(self):
        user = CustomUser.objects.create_user(
            email="new@example.com",
            username="newuser",
            first_name="New",
            password="testpass123"
        )
        assert user.email == "new@example.com"
        assert user.check_password("testpass123")

    def test_create_user_no_email_raises(self):
        with pytest.raises(ValueError, match="Email must be set"):
            CustomUser.objects.create_user(email="", username="u", first_name="U", password="p")

    def test_create_superuser(self):
        admin = CustomUser.objects.create_superuser(
            email="admin@example.com",
            username="admin",
            first_name="Admin",
            password="admin123"
        )
        assert admin.is_staff is True
        assert admin.is_superuser is True

    def test_create_superuser_defaults_to_admin_role(self):
        admin = CustomUser.objects.create_superuser(
            email="admin2@example.com",
            username="admin2",
            first_name="Admin",
            password="admin123"
        )
        assert admin.user_type == "admin"
        assert not Student.objects.filter(user=admin).exists()

    def test_create_superuser_honours_explicit_role(self):
        admin = CustomUser.objects.create_superuser(
            email="admin3@example.com",
            username="admin3",
            first_name="Admin",
            password="admin123",
            user_type="student",
        )
        assert admin.user_type == "student"
        # A superuser never gets a Student profile, even with a student role.
        assert not Student.objects.filter(user=admin).exists()


class TestCustomUserProperties:
    def test_full_name(self):
        user = CustomUser.objects.create_user(
            email="test@example.com", username="test", first_name="John",
            last_name="Doe", password="p"
        )
        assert user.full_name == "John Doe"

    def test_get_user_type_display_name_admin(self):
        user = CustomUser.objects.create_user(
            email="a@example.com", username="a", first_name="A",
            password="p", user_type='admin'
        )
        assert user.get_user_type_display_name() == "Admin"

    def test_get_user_type_display_name_student(self):
        user = CustomUser.objects.create_user(
            email="s@example.com", username="s", first_name="S",
            password="p", user_type='student'
        )
        assert user.get_user_type_display_name() == "Student"

    def test_str(self):
        user = CustomUser.objects.create_user(
            email="str@example.com", username="str", first_name="Str",
            password="p"
        )
        assert str(user) == "str@example.com"


class TestUserSignals:
    def test_auto_userprofile_created(self):
        user = CustomUser.objects.create_user(
            email="p@example.com", username="p", first_name="P",
            password="p"
        )
        assert UserProfile.objects.filter(user=user).exists()

    def test_auto_student_created_for_student_type(self):
        user = CustomUser.objects.create_user(
            email="s@example.com", username="s", first_name="S",
            password="p", user_type='student'
        )
        assert Student.objects.filter(user=user).exists()

    def test_no_student_for_admin_type(self):
        user = CustomUser.objects.create_user(
            email="a@example.com", username="a", first_name="A",
            password="p", user_type='admin'
        )
        assert not Student.objects.filter(user=user).exists()

    def test_auto_wishlist_not_in_users_app(self):
        pass


class TestStudentModel:
    def test_full_name_delegates_to_user(self):
        user = CustomUser.objects.create_user(
            email="stu@example.com", username="stu", first_name="Jane",
            last_name="Doe", password="p", user_type='student'
        )
        student = Student.objects.get(user=user)
        assert student.full_name == "Jane Doe"

    def test_email_delegates_to_user(self):
        user = CustomUser.objects.create_user(
            email="stu2@example.com", username="stu2", first_name="J",
            password="p", user_type='student'
        )
        student = Student.objects.get(user=user)
        assert student.email == "stu2@example.com"

    def test_str(self):
        user = CustomUser.objects.create_user(
            email="s3@example.com", username="s3", first_name="Sam",
            last_name="Smith", password="p", user_type='student'
        )
        student = Student.objects.get(user=user)
        assert str(student) == "Sam Smith (Student)"


class TestUserProfile:
    def test_str(self):
        user = CustomUser.objects.create_user(
            email="up@example.com", username="up", first_name="U",
            password="p"
        )
        profile = UserProfile.objects.get(user=user)
        assert str(profile) == user.username

    def test_default_avatar(self):
        user = CustomUser.objects.create_user(
            email="up2@example.com", username="up2", first_name="U2",
            password="p"
        )
        profile = UserProfile.objects.get(user=user)
        assert profile.avatar == 'avatars/default.jpg'


class TestUser2FA:
    def test_2fa_disabled_by_default(self):
        user = CustomUser.objects.create_user(
            email="2fa@example.com", username="2fa", first_name="2FA",
            password="p", user_type='student'
        )
        assert user.is_2fa_enabled() is False

    def test_enable_2fa(self):
        user = CustomUser.objects.create_user(
            email="2fa2@example.com", username="2fa2", first_name="2FA",
            password="p", user_type='student'
        )
        user.two_factor_enabled = True
        user.save()
        assert user.is_2fa_enabled() is True

    def test_generate_backup_codes(self):
        user = CustomUser.objects.create_user(
            email="bc@example.com", username="bc", first_name="B",
            password="p", user_type='student'
        )
        codes = user.generate_backup_codes(count=4)
        assert len(codes) == 4
        assert len(user.backup_codes) == 4

    def test_verify_backup_code_valid(self):
        user = CustomUser.objects.create_user(
            email="bc2@example.com", username="bc2", first_name="B2",
            password="p", user_type='student'
        )
        codes = user.generate_backup_codes(count=2)
        first_code = codes[0]
        result = user.verify_backup_code(first_code)
        assert result is True
        assert first_code not in user.backup_codes

    def test_verify_backup_code_invalid(self):
        user = CustomUser.objects.create_user(
            email="bc3@example.com", username="bc3", first_name="B3",
            password="p", user_type='student'
        )
        user.generate_backup_codes(count=2)
        result = user.verify_backup_code("INVALID-CODE")
        assert result is False
