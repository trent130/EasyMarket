import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from tests.factories import CustomUserFactory, StudentFactory

# users/management/commands/test_fixtures.py is a management command that
# clears the database before recreating demo data. It must never be collected
# as a test module, or a test run could wipe the test database mid-suite.
collect_ignore = ["users/management/commands/test_fixtures.py"]


def _jwt_client(user):
    """Return an APIClient authenticated as ``user`` with a JWT."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


@pytest.fixture
def api_client():
    """Unauthenticated DRF API client."""
    return APIClient()


@pytest.fixture
def user(db):
    """A saved regular user, built through the factory."""
    return CustomUserFactory()


@pytest.fixture
def auth_client():
    """Factory: ``auth_client(user)`` returns a JWT-authenticated APIClient."""
    return _jwt_client


@pytest.fixture
def student(db):
    """A saved student profile (with its user)."""
    return StudentFactory()


@pytest.fixture
def student_client(student):
    """API client authenticated as ``student.user``."""
    return _jwt_client(student.user)


@pytest.fixture
def admin_user(db):
    """A saved staff/superuser account."""
    return CustomUserFactory(is_staff=True, is_superuser=True, user_type="admin")


@pytest.fixture
def admin_client(admin_user):
    """API client authenticated as ``admin_user``."""
    return _jwt_client(admin_user)
