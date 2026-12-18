import pytest


@pytest.fixture(autouse=True)
def fast_hashers(settings):
    """Keep password hashing cheap; production hashers stay untouched."""
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
