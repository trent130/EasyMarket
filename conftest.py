import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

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
def jwt_client_factory():
    """Factory: ``jwt_client_factory(user)`` returns a JWT-authenticated APIClient."""
    return _jwt_client
