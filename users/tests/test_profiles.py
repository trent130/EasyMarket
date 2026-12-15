"""Unit tests for the shared seller-profile helper."""
import pytest
from rest_framework.exceptions import PermissionDenied

from tests.factories import CustomUserFactory, StudentFactory
from users.utils.profiles import require_student_profile

pytestmark = pytest.mark.django_db


def test_admin_role_is_denied_seller_endpoints():
    # No is_staff needed: the model role is the app-level admin definition.
    admin = CustomUserFactory(user_type='admin', is_staff=False)

    with pytest.raises(PermissionDenied, match='Admin accounts'):
        require_student_profile(admin)


def test_seller_profile_is_returned():
    student = StudentFactory()

    assert require_student_profile(student.user) == student
