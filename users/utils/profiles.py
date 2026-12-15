"""Helpers for resolving profile rows shared by API views and serializers."""
from rest_framework.exceptions import PermissionDenied

from users.permissions import is_admin_user


def require_student_profile(user):
    """Return the user's Student profile or raise a clear 403.

    Admin accounts are not sellers: they administer products through the admin
    API, so they get an explicit denial instead of a 500 when they have no
    Student row. Any other account without a seller profile is denied too.
    """
    if is_admin_user(user):
        raise PermissionDenied(
            'Admin accounts cannot use seller endpoints. '
            'Manage products from the admin dashboard.'
        )
    student = getattr(user, 'student_profile', None)
    if student is None:
        raise PermissionDenied(
            'A seller (Student) profile is required for this action.'
        )
    return student
