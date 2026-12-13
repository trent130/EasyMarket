import pytest
from django.core.cache import cache, caches


@pytest.fixture(autouse=True)
def clear_cache_between_tests():
    """Keep throttle/lockout counters from leaking between tests."""
    cache.clear()
    caches['security'].clear()
    yield
    cache.clear()
    caches['security'].clear()
