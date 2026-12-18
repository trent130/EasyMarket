"""Product views, split by concern.

This used to be a single ``products/views.py``. ``ProductViewSet`` is
composed from a browsing mixin and a management mixin so each file keeps
one responsibility; the names used by URLs and tests are re-exported here.
"""

from .categories import CategoryViewSet
from .product_viewsets import ProductViewSet

__all__ = [
    'CategoryViewSet',
    'ProductViewSet',
]
