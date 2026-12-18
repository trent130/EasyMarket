"""Product serializers, split by concern.

This used to be a single ``products/serializers.py``. Every name imported
from ``products.serializers`` is re-exported here so callers are unchanged.
"""

from .catalog import (
    CategorySerializer,
    ProductDetailSerializer,
    ProductListSerializer,
    ProductSerializer,
    ProductVariantSerializer,
    ReviewSerializer,
)
from .common import paid_sale_stats, product_status
from .management import (
    ProductBulkActionSerializer,
    ProductCreateSerializer,
    ProductDraftSerializer,
    ProductUpdateSerializer,
)
from .query import (
    ImageUploadSerializer,
    ProductSearchSerializer,
    ProductValidationSerializer,
)

__all__ = [
    'CategorySerializer',
    'ImageUploadSerializer',
    'ProductBulkActionSerializer',
    'ProductCreateSerializer',
    'ProductDetailSerializer',
    'ProductDraftSerializer',
    'ProductListSerializer',
    'ProductSearchSerializer',
    'ProductSerializer',
    'ProductUpdateSerializer',
    'ProductValidationSerializer',
    'ProductVariantSerializer',
    'ReviewSerializer',
    'paid_sale_stats',
    'product_status',
]
