"""Unit tests for the role-based permission classes."""
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser

from tests.factories import CustomUserFactory, ProductFactory
from users.permissions import (
    IsAdmin,
    IsAppAdmin,
    IsCustomer,
    IsOwnerOrAdmin,
    IsStudent,
    IsStudentOrAdmin,
    is_admin_user,
)

pytestmark = pytest.mark.django_db


def _request(user):
    return SimpleNamespace(user=user)


@pytest.mark.parametrize(
    'permission, role, expected',
    [
        (IsAdmin, 'admin', True),
        (IsAdmin, 'student', False),
        (IsStudent, 'student', True),
        (IsStudent, 'admin', False),
        (IsCustomer, 'customer', True),
        (IsCustomer, 'student', False),
        (IsStudentOrAdmin, 'student', True),
        (IsStudentOrAdmin, 'admin', True),
        (IsStudentOrAdmin, 'customer', False),
    ],
)
def test_role_permissions(permission, role, expected):
    user = CustomUserFactory(user_type=role)

    assert permission().has_permission(_request(user), None) is expected


@pytest.mark.parametrize(
    'permission',
    [IsAdmin, IsAppAdmin, IsStudent, IsCustomer, IsStudentOrAdmin, IsOwnerOrAdmin],
)
def test_anonymous_is_rejected(permission):
    assert permission().has_permission(_request(AnonymousUser()), None) is False


@pytest.mark.parametrize(
    'user_type, is_staff, expected',
    [
        ('admin', False, True),   # the model role alone is enough
        ('admin', True, True),
        ('student', True, True),  # legacy staff accounts keep working
        ('student', False, False),
        ('customer', False, False),
    ],
)
def test_is_admin_user_is_the_single_definition(user_type, is_staff, expected):
    user = CustomUserFactory(user_type=user_type, is_staff=is_staff)

    assert is_admin_user(user) is expected
    assert IsAppAdmin().has_permission(_request(user), None) is expected


class TestIsOwnerOrAdminObjectPermission:
    def test_owner_is_allowed(self):
        product = ProductFactory()

        assert IsOwnerOrAdmin().has_object_permission(
            _request(product.student.user), None, product
        ) is True

    def test_other_user_is_denied(self):
        product = ProductFactory()

        assert IsOwnerOrAdmin().has_object_permission(
            _request(CustomUserFactory()), None, product
        ) is False

    def test_admin_is_allowed(self):
        product = ProductFactory()
        admin = CustomUserFactory(user_type='admin')

        assert IsOwnerOrAdmin().has_object_permission(
            _request(admin), None, product
        ) is True
