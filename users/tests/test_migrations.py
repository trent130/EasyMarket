import importlib

import pytest
from django.apps import apps as django_apps

from tests.factories import ProductFactory
from users.models import CustomUser, Student

pytestmark = pytest.mark.django_db


def _run_promotion():
    """Run the 0008 data-migration function against the real (test) apps."""
    module = importlib.import_module(
        'users.migrations.0008_promote_superusers_to_admin'
    )
    module.promote_superusers(django_apps, None)


class TestPromoteSuperusersMigration:
    def test_promotes_superusers_and_removes_only_empty_student_profiles(self):
        empty = CustomUser.objects.create_superuser(
            email='empty-super@example.com', username='empty-super',
            first_name='Empty', password='x',
        )
        CustomUser.objects.filter(pk=empty.pk).update(user_type='student')
        empty_student = Student.objects.create(user=empty)

        busy = CustomUser.objects.create_superuser(
            email='busy-super@example.com', username='busy-super',
            first_name='Busy', password='x',
        )
        CustomUser.objects.filter(pk=busy.pk).update(user_type='student')
        busy_student = Student.objects.create(user=busy)
        ProductFactory(student=busy_student)

        regular = CustomUser.objects.create_user(
            email='regular@example.com', username='regular',
            first_name='Regular', password='x', user_type='student',
        )
        regular_student = regular.student_profile

        _run_promotion()

        empty.refresh_from_db()
        busy.refresh_from_db()
        regular.refresh_from_db()
        assert empty.user_type == 'admin'
        assert busy.user_type == 'admin'
        assert regular.user_type == 'student'
        assert not Student.objects.filter(pk=empty_student.pk).exists()
        assert Student.objects.filter(pk=busy_student.pk).exists()
        assert Student.objects.filter(pk=regular_student.pk).exists()
