import pytest


@pytest.fixture(autouse=True)
def _clear_mpesa_token_cache():
    """Keep the OAuth token cache from leaking between tests."""
    from django.core.cache import cache

    from payment.config import CACHE_SETTINGS

    cache.delete(CACHE_SETTINGS['access_token_key'])
    yield
