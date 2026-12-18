import hashlib
import logging
from urllib.parse import urlencode

from django.core.cache import cache
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from ..models import Product
from ..search import search_products
from ..serializers import (
    ProductDetailSerializer,
    ProductListSerializer,
    ProductSearchSerializer,
)
from .cache import (
    CACHE_PREFIX,
    CACHE_TTL,
    get_cache_key,
    is_publicly_visible,
)

logger = logging.getLogger(__name__)


class ProductBrowsingMixin:
    """Public read paths of ``ProductViewSet``: object lookup, detail caching
    and the catalog feeds (search, conditions, featured, trending)."""

    def get_object(self):
        """Get single object with slug support"""
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_value = self.kwargs[lookup_url_kwarg]

        logger.debug(f"Looking up product with value: {lookup_value}")

        # Try to get by slug first, then by ID
        try:
            queryset = self.get_queryset()
            if lookup_value.isdigit():
                # If it's a number, try ID first
                logger.debug(f"Trying ID lookup for: {lookup_value}")
                product = get_object_or_404(queryset, id=lookup_value)
            else:
                # If it's not a number, treat as slug
                logger.debug(f"Trying slug lookup for: {lookup_value}")
                product = get_object_or_404(queryset, slug=lookup_value)

            logger.debug(f"Found product: {product.title} (slug: {product.slug})")
            return product

        except Http404:
            logger.error(f"Product not found for {lookup_value}")
            # If slug lookup fails and it's not a digit, try as ID anyway
            if not lookup_value.isdigit():
                try:
                    logger.debug(f"Fallback: trying ID lookup for non-digit: {lookup_value}")
                    return get_object_or_404(queryset, id=int(lookup_value))
                except (ValueError, Http404):
                    logger.error(f"Fallback also failed for {lookup_value}")
                    pass
            raise Http404(f"Product with identifier '{lookup_value}' not found")


    def increment_views(self, product_id, request):
        """Increment a product's view counter, at most once per visitor per hour.

        The cooldown keeps write load bounded on a hot listing; responses
        always show the live counter, so the cap never makes it stale.
        """
        if request.user.is_authenticated:
            user_key = request.user.id
        else:
            user_key = request.META.get('REMOTE_ADDR', 'anonymous')
        cache_key = f'product_view_{product_id}_{user_key}'
        if not cache.get(cache_key):
            Product.objects.filter(id=product_id).update(views_count=F('views_count') + 1)
            # cache to prevent frequent updates
            cache.set(cache_key, True, 3600)  # 1 hour cooldown per visitor

    def _fresh_views_count(self, product_id):
        """Read the current view counter from the database."""
        return (
            Product.objects.filter(pk=product_id)
            .values_list('views_count', flat=True)
            .first()
            or 0
        )

    def _cacheable_payload(self, data):
        """Strip the volatile view counter before caching a detail response."""
        payload = dict(data)
        payload.pop('views_count', None)
        statistics = payload.get('statistics')
        if isinstance(statistics, dict):
            payload['statistics'] = {
                key: value for key, value in statistics.items() if key != 'views_count'
            }
        return payload

    def _with_fresh_views_count(self, data):
        """Restore the live view counter on a cached detail payload."""
        payload = dict(data)
        product_id = payload.get('id')
        views_count = self._fresh_views_count(product_id) if product_id else 0
        payload['views_count'] = views_count
        statistics = payload.get('statistics')
        if isinstance(statistics, dict):
            payload['statistics'] = {**statistics, 'views_count': views_count}
        return payload


    def retrieve(self, request, *args, **kwargs):
        """Retrieve a product with caching and view count increment"""
        try:
            # Get the lookup value
            lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
            lookup_value = self.kwargs.get(lookup_url_kwarg)

            logger.debug(f"retrieve() called with lookup_value: {lookup_value}")

            if not lookup_value:
                logger.error("No lookup value found in kwargs")
                return Response({
                    'detail': 'Product identifier not provided'
                }, status=status.HTTP_400_BAD_REQUEST)

            # Keep id and slug lookups in separate cache namespaces so a
            # numeric slug can never satisfy a numeric primary-key lookup.
            lookup_kind = 'detail:id' if lookup_value.isdigit() else 'detail:slug'
            cache_key = get_cache_key(lookup_kind, lookup_value)
            cached_results = None if request.user.is_authenticated else cache.get(cache_key)

            if cached_results is not None:
                logger.debug(f"Returning cached product data for: {lookup_value}")
                # A cached payload is only served while the product is still
                # publicly visible; deactivation may not have reached every
                # key spelling, so re-check before trusting the entry.
                if cached_results.get('id') and is_publicly_visible(cached_results['id']):
                    # The counter is not cached, so keep counting even when
                    # the rest of the payload is served from cache.
                    self.increment_views(cached_results['id'], request)
                    return Response(self._with_fresh_views_count(cached_results))
                cache.delete(cache_key)

            # Get product
            product = self.get_object()

            # Increment views count (rate limited per visitor) and read the
            # live value back for the response.
            self.increment_views(product.pk, request)
            product.views_count = self._fresh_views_count(product.pk)

            # Serialize the product
            serializer = self.get_serializer(product)
            data = serializer.data

            # Cache the serialized data for 1 hour, without the view counter:
            # the counter changes on every request and is restored on reads.
            if not request.user.is_authenticated:
                logger.debug(f"Caching product data for: {lookup_value}")
                cache.set(cache_key, self._cacheable_payload(data), timeout=3600)

            return Response(data)

        except Http404:
            lookup_value = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field, 'unknown')
            logger.warning(f"Product not found for: {lookup_value}")
            return Response({
                'detail': 'Product not found'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            lookup_value = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field, 'unknown')
            logger.error(f"Error retrieving product {lookup_value}: {str(e)}")
            return Response({
                'detail': 'An unexpected error occurred'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


    def retrieve_by_slug(self, request, slug=None):
        """
        Retrieve a product by its slug with caching
        This method is called directly from URL patterns, not as a DRF action
        """
        try:
            cache_key = get_cache_key('detail:slug', slug)
            cached_results = None if request.user.is_authenticated else cache.get(cache_key)

            if cached_results is not None:
                logger.debug(f"Returning cached product data for slug: {slug}")
                if cached_results.get('id') and is_publicly_visible(cached_results['id']):
                    self.increment_views(cached_results['id'], request)
                    return Response(self._with_fresh_views_count(cached_results))
                cache.delete(cache_key)

            # Get product by slug
            product = get_object_or_404(
                Product.objects.with_stats(request.user),
                slug=slug,
                is_active=True,
                is_draft=False,
            )

            # Increment views count (rate limited per visitor) and read the
            # live value back for the response.
            self.increment_views(product.pk, request)
            product.views_count = self._fresh_views_count(product.pk)

            # Serialize the product
            serializer = ProductDetailSerializer(product, context={'request': request})
            data = serializer.data

            # Cache the serialized data for 1 hour, without the view counter.
            if not request.user.is_authenticated:
                logger.debug(f"Caching product data for slug: {slug}")
                cache.set(cache_key, self._cacheable_payload(data), timeout=3600)

            return Response(data)

        except (Http404, Product.DoesNotExist):
            logger.warning(f"Product not found for slug: {slug}")
            return Response({
                'detail': 'Product not found'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            # Log the error
            logger.error(f"Error retrieving product by slug {slug}: {str(e)}")
            return Response({
                'detail': 'An unexpected error occurred'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


    @action(detail=False, methods=['get'])
    def search(self, request):
        """Advanced product search with caching"""
        serializer = ProductSearchSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        canonical_params = urlencode(sorted(request.query_params.lists()), doseq=True)
        cache_key = get_cache_key(
            'search',
            hashlib.sha256(canonical_params.encode('utf-8')).hexdigest(),
        )
        cached_results = None if request.user.is_authenticated else cache.get(cache_key)
        
        if cached_results:
            return Response(cached_results)

        # The frontend sends the canonical `q`; keep `query` for older clients.
        query = request.query_params.get('q') or data.get('query')
        queryset = search_products(
            query=query,
            filters={
                'category': data.get('category'),
                'min_price': data.get('min_price'),
                'max_price': data.get('max_price'),
                'condition': data.get('condition'),
                'sort_by': data.get('sort_by'),
                'in_stock': data.get('in_stock'),
            }
        ).filter(is_active=True, is_draft=False).with_stats(request.user)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = ProductListSerializer(page, many=True, context={'request': request})
            response_data = self.get_paginated_response(serializer.data).data
        else:
            serializer = ProductListSerializer(queryset, many=True, context={'request': request})
            response_data = serializer.data
        
        if not request.user.is_authenticated:
            cache.set(cache_key, response_data, CACHE_TTL)
        return Response(response_data)


    @action(detail=False, methods=['get'])
    def conditions(self, request):
        """Get product condition choices for frontend forms"""
        try:
            cache_key = f'{CACHE_PREFIX}conditions'
            cached_results = None if request.user.is_authenticated else cache.get(cache_key)

            if cached_results is not None:
                return Response(cached_results)

            # Convert condition choices to frontend-friendly format
            conditions = [
                {
                    'value': choice[0],
                    'label': choice[1],
                    'display_name': choice[1]
                }
                for choice in Product.CONDITION_CHOICES
            ]

            response_data = {
                'conditions': conditions,
                'default': 'new'
            }

            # Cache for 24 hours since conditions rarely change
            cache.set(cache_key, response_data, 86400)
            return Response(response_data)

        except Exception as e:
            logger.error(f"Error in conditions endpoint: {str(e)}")
            return Response({
                'detail': 'An unexpected error occurred'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


    @action(detail=False, methods=['get'])
    def featured(self, request):
        """Get featured products with caching"""
        try:
            cache_key = get_cache_key('featured', '')
            cached_results = None if request.user.is_authenticated else cache.get(cache_key)

            if cached_results is not None:
                return Response(cached_results)

            queryset = self.get_queryset().filter(
                featured=True,
                stock__gt=F('reserved_stock')
            ).order_by('-created_at')[:8]

            serializer = ProductListSerializer(
                queryset,
                many=True,
                context={'request': request}
            )
            response_data = serializer.data
            if not request.user.is_authenticated:
                cache.set(cache_key, response_data, CACHE_TTL)
            return Response(response_data)

        except Exception as e:
            logger.error(f"Error in featured products: {str(e)}")
            return Response({
                'detail': 'An unexpected error occurred'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


    @action(detail=False, methods=['get'])
    def trending(self, request):
        """Get trending products based on views, sales and ratings"""
        try:
            cache_key = get_cache_key('trending', '')
            cached_results = None if request.user.is_authenticated else cache.get(cache_key)

            if cached_results is not None:
                return Response(cached_results)

            # Simple approach: get products with high view counts and sales
            # Order by a combination of views and sales
            queryset = self.get_queryset().filter(
                stock__gt=F('reserved_stock')
            ).order_by('-views_count', '-total_sales')[:8]

            serializer = ProductListSerializer(
                queryset,
                many=True,
                context={'request': request}
            )
            response_data = serializer.data
            if not request.user.is_authenticated:
                cache.set(cache_key, response_data, CACHE_TTL)
            return Response(response_data)

        except Exception as e:
            logger.error(f"Error in trending products: {str(e)}")
            return Response({
                'detail': 'An unexpected error occurred'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
