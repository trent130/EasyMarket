from django.db.models import Prefetch
from rest_framework import filters, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated

from marketplace.models import Review
from users.pagination import StandardPagination
from users.permissions import TwoFactorVerified

from ..models import Product
from ..serializers import (
    ProductCreateSerializer,
    ProductDetailSerializer,
    ProductListSerializer,
    ProductUpdateSerializer,
)
from .product_browsing import ProductBrowsingMixin
from .product_management import ProductManagementMixin


class ProductViewSet(ProductBrowsingMixin, ProductManagementMixin, viewsets.ModelViewSet):
    """Product API: public browsing plus seller management.

    The behaviour lives in the two mixins; this class only holds the
    shared configuration, permissions, queryset and serializer selection.
    """

    permission_classes = [AllowAny]
    pagination_class = StandardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['title', 'description', 'category__name']
    ordering_fields = ['price', 'created_at', 'title', 'stock']
    ordering = ['-created_at']
    lookup_field = 'slug'

    def get_permissions(self):
        """
        Instantiate and return the list of permissions that this view requires.
        """
        if self.action in [
            'create', 'update', 'partial_update', 'destroy', 'my_products',
            'save_draft', 'manage_draft', 'publish_draft', 'bulk_action',
            'update_stock', 'upload_image', 'delete_image',
        ]:
            permission_classes = [IsAuthenticated, TwoFactorVerified]
        else:
            permission_classes = [AllowAny]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        """
        Override get_queryset to include necessary joins and annotations.

        The included annotations are:

        - avg_rating: the average rating of the product
        - total_sales_amount: the total amount of money the product has made in sales
        """
        queryset = Product.objects.select_related(
            'category',
            'student',
            'student__user'
        ).prefetch_related(
            Prefetch(
                'reviews',
                queryset=Review.objects.select_related('reviewer').order_by('-timestamp')
            ),
            'variants'
        ).with_stats(self.request.user)

        owner_only_actions = {
            'create', 'update', 'partial_update', 'destroy', 'my_products',
            'save_draft', 'manage_draft', 'publish_draft', 'bulk_action',
            'update_stock', 'upload_image', 'delete_image',
        }
        if self.action in owner_only_actions:
            if not self.request.user.is_authenticated:
                return queryset.none()
            queryset = queryset.filter(student__user=self.request.user)
        else:
            queryset = queryset.filter(is_active=True, is_draft=False)

        return queryset

    def get_serializer_class(self):
        """
        Return the appropriate serializer class based on the current action.

        - For 'list' action, return ProductListSerializer.
        - For 'create' action, return ProductCreateSerializer.
        - For 'update' and 'partial_update' actions, return ProductUpdateSerializer.
        - For other actions, return ProductDetailSerializer.
        """
        if self.action == 'list':
            return ProductListSerializer
        elif self.action == 'create':
            return ProductCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return ProductUpdateSerializer
        return ProductDetailSerializer
