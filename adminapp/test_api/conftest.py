import pytest

from tests.factories import CustomUserFactory


@pytest.fixture(autouse=True)
def _media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    settings.SECURE_SSL_REDIRECT = False
    return tmp_path


@pytest.fixture
def admin_user():
    return CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')


@pytest.fixture
def admin_client(jwt_client_factory, admin_user):
    return jwt_client_factory(admin_user)
