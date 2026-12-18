import logging

from django.core.cache import cache
from django.db.models import Count, Q
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ..models import Category, Product
from ..serializers import (
    CategorySerializer,
    ProductListSerializer,
)
from .cache import (
    CACHE_PREFIX,
    CACHE_TTL,
    get_cache_key,
)

logger = logging.getLogger(__name__)


class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [AllowAny]
    serializer_class = CategorySerializer
    lookup_field = 'slug'

    def get_queryset(self):
        """Get categories with caching"""
        cache_key = f'{CACHE_PREFIX}categories'
        queryset = cache.get(cache_key)
        
        if queryset is None:
            queryset = Category.objects.filter(is_active=True).annotate(
                products_count=Count('products', filter=Q(products__is_active=True))
            )
            cache.set(cache_key, queryset, CACHE_TTL)
        
        return queryset

    @action(detail=True, methods=['get'])
    def products(self, request, slug=None):
        """Get category products with caching"""
        category = self.get_object()
        cache_key = get_cache_key('category_products', category.id)
        cached_results = None if request.user.is_authenticated else cache.get(cache_key)

        if cached_results:
            return Response(cached_results)

        products = Product.objects.filter(
            category=category,
            is_active=True,
            is_draft=False,
        ).select_related(
            'category', 'student', 'student__user'
        ).prefetch_related('reviews').with_stats(request.user)

        page = self.paginate_queryset(products)
        if page is not None:
            serializer = ProductListSerializer(page, many=True, context={'request': request})
            response_data = self.get_paginated_response(serializer.data).data
        else:
            serializer = ProductListSerializer(products, many=True, context={'request': request})
            response_data = serializer.data

        if not request.user.is_authenticated:
            cache.set(cache_key, response_data, CACHE_TTL)
        return Response(response_data)

    @action(detail=False, methods=['get'], url_path='stats')
    def stats(self, request):
        """Return each category with its active product count"""
        categories = Category.objects.filter(is_active=True).annotate(
            product_count=Count('products', filter=Q(products__is_active=True))
        )
        data = [
            {
                'id': cat.id,
                'name': cat.name,
                'slug': cat.slug,
                'product_count': cat.product_count,
            }
            for cat in categories
        ]
        return Response({'count': len(data), 'categories': data})
