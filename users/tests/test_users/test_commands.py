import pytest

from users.models import CustomUser

pytestmark = pytest.mark.django_db


class TestCreateTestDataCommand:
    def test_rerun_corrects_user_types(self):
        from users.management.commands.create_test_data import Command

        CustomUser.objects.create_user(
            email="admin@example.com", username="admin", first_name="Admin",
            password="x", user_type="customer",
        )
        CustomUser.objects.create_user(
            email="john.doe@student.edu", username="johndoe", first_name="John",
            password="x", user_type="customer",
        )
        CustomUser.objects.create_user(
            email="customer1@example.com", username="customer1", first_name="Robert",
            password="x", user_type="student",
        )

        Command().create_users()

        assert CustomUser.objects.get(username="admin").user_type == "admin"
        assert CustomUser.objects.get(username="johndoe").user_type == "student"
        assert CustomUser.objects.get(username="customer1").user_type == "customer"
