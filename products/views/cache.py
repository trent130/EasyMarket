
from django.conf import settings
from django.core.cache import cache

from ..models import Product

# Cache configuration
CACHE_TTL = getattr(settings, 'PRODUCT_CACHE_TTL', 3600)  # 1 hour default
# Bump the namespace when response visibility or serialization changes so
# stale public entries cannot bypass the current queryset policy.
CACHE_PREFIX = 'products:v2:'


def get_cache_key(prefix, identifier):
    """Generate cache key with prefix"""
    return f'{CACHE_PREFIX}{prefix}:{identifier}'


def invalidate_product_cache(slug=None, product_id=None):
    """Invalidate product caches, compatible with any cache backend"""
    if hasattr(cache, 'delete_pattern'):
        cache.delete_pattern(f'{CACHE_PREFIX}list:*')
    if slug:
        cache.delete(get_cache_key('detail:slug', slug))
    if product_id is not None:
        cache.delete(get_cache_key('detail:id', product_id))


def is_publicly_visible(product_id):
    """Whether a cached product id still resolves for anonymous visitors."""
    return Product.objects.visible().filter(pk=product_id).exists()
