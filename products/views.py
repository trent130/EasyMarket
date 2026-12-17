import hashlib
import logging
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models import Count, F, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from marketplace.models import Review
from users.pagination import StandardPagination
from users.permissions import TwoFactorVerified
from users.utils.profiles import require_student_profile

from .models import Category, Product, ProductVariant
from .search import search_products
from .serializers import (
    CategorySerializer,
    ImageUploadSerializer,
    ProductBulkActionSerializer,
    ProductCreateSerializer,
    ProductDetailSerializer,
    ProductDraftSerializer,
    ProductListSerializer,
    ProductSearchSerializer,
    ProductUpdateSerializer,
    ProductValidationSerializer,
)

logger = logging.getLogger(__name__)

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


class ProductViewSet(viewsets.ModelViewSet):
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

    def perform_create(self, serializer):
        """Create product with inventory tracking"""
        student = require_student_profile(self.request.user)
        product = serializer.save(student=student)
        product.total_sales = 0
        product.total_revenue = 0
        product.save()
        invalidate_product_cache()
        logger.info(f'Product created: {product.id} by student {student.id}')

    def perform_update(self, serializer):
        """Update product with cache management"""
        product = serializer.save()
        invalidate_product_cache(slug=product.slug, product_id=product.pk)
        logger.info(f'Product updated: {product.id}')

    def perform_destroy(self, instance):
        """Soft delete with cache management"""
        instance.is_active = False
        instance.save()
        invalidate_product_cache(slug=instance.slug, product_id=instance.pk)
        logger.info(f'Product deactivated: {instance.id}')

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

    @action(detail=True, methods=['post'])
    def update_stock(self, request, slug=None):
        """Update product stock with validation"""
        product = self.get_object()
        try:
            new_stock = int(request.data.get('stock', 0))
            variant_id = request.data.get('variant_id')
            if new_stock < 0:
                raise ValueError("Stock cannot be negative")

            if variant_id:
                variant = product.variants.get(id=variant_id)
                # Conditional update: the reserved check runs against the
                # database, so a stale variant instance cannot clobber it.
                updated = ProductVariant.objects.filter(
                    id=variant.id,
                    reserved_stock__lte=new_stock,
                ).update(stock=new_stock, updated_at=timezone.now())
                if not updated:
                    raise ValueError("New stock cannot be less than reserved stock")
            else:
                product.update_stock(new_stock)
            
            invalidate_product_cache(slug=product.slug, product_id=product.pk)
            serializer = self.get_serializer(product)
            return Response(serializer.data)
        except (TypeError, ValueError, ValidationError) as e:
            message = (
                e.messages[0] if isinstance(e, ValidationError) else str(e)
            )
            return Response(
                {'error': message}, status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['post'])
    def bulk_action(self, request):
        """Bulk actions with validation and cache management"""
        serializer = ProductBulkActionSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        products = Product.objects.filter(
            id__in=serializer.validated_data['product_ids'],
            student__user=request.user
        )

        if not products.exists():
            return Response({'error': 'No valid products found'}, status=status.HTTP_404_NOT_FOUND)

        action = serializer.validated_data['action']
        update_data = {'is_active': action != 'deactivate'}
        products.update(**update_data)

        invalidate_product_cache()
        for product in products:
            cache.delete(get_cache_key('detail:slug', product.slug))
            cache.delete(get_cache_key('detail:id', product.pk))

        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def my_products(self, request):
        """Get current user's products including drafts"""
        student = require_student_profile(request.user)
        queryset = self.get_queryset().filter(student=student)
        params = request.query_params

        # Filter by draft status if specified
        is_draft = params.get('is_draft')
        if is_draft is not None:
            queryset = queryset.filter(is_draft=is_draft.lower() == 'true')

        # Status buckets used by the seller dashboard (draft/active/sold).
        status_filter = params.get('status')
        if status_filter and status_filter != 'all':
            if status_filter == 'draft':
                queryset = queryset.filter(is_draft=True)
            elif status_filter == 'active':
                queryset = queryset.filter(
                    is_draft=False, is_active=True, stock__gt=0
                )
            elif status_filter == 'sold':
                queryset = queryset.filter(is_draft=False, stock=0)

        search = params.get('search')
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) | Q(description__icontains=search)
            )

        category = params.get('category')
        if category and category != 'all':
            if category.isdigit():
                queryset = queryset.filter(category_id=category)
            else:
                queryset = queryset.filter(category__slug=category)

        # Honour the dashboard's page size (page_size or its limit alias).
        page_size = params.get('page_size') or params.get('limit')
        if page_size is not None:
            try:
                page_size = int(page_size)
            except (TypeError, ValueError):
                page_size = None
            if page_size and page_size > 0 and self.paginator is not None:
                self.paginator.page_size = page_size

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = ProductListSerializer(
                page,
                many=True,
                context={'request': request}
            )
            return self.get_paginated_response(serializer.data)

        serializer = ProductListSerializer(
            queryset,
            many=True,
            context={'request': request}
        )
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def validate_product(self, request):
        """Validate product data before saving"""
        serializer = ProductValidationSerializer(data=request.data)
        if serializer.is_valid():
            validation_result = serializer.validated_data
            return Response(validation_result)
        else:
            return Response({
                'is_valid': False,
                'errors': serializer.errors,
                'warnings': [],
                'data': request.data
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='draft')
    def save_draft(self, request):
        """Save product as draft"""
        serializer = ProductDraftSerializer(
            data=request.data,
            context={'request': request}
        )
        if serializer.is_valid():
            product = serializer.save()
            return Response(
                ProductDraftSerializer(product, context={'request': request}).data,
                status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get', 'patch', 'delete'], url_path='draft')
    def manage_draft(self, request, pk=None, slug=None):
        """Get, update, or delete a draft"""
        student = require_student_profile(request.user)
        product_lookup = {'id': pk} if pk is not None else {'slug': slug}
        product = get_object_or_404(
            Product,
            **product_lookup,
            student=student,
            is_draft=True
        )

        if request.method == 'GET':
            serializer = ProductDraftSerializer(
                product,
                context={'request': request}
            )
            return Response(serializer.data)

        elif request.method == 'PATCH':
            serializer = ProductDraftSerializer(
                product,
                data=request.data,
                partial=True,
                context={'request': request}
            )
            if serializer.is_valid():
                product = serializer.save()
                return Response(
                    ProductDraftSerializer(product, context={'request': request}).data
                )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        elif request.method == 'DELETE':
            product.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)


    @action(detail=True, methods=['post'], url_path='draft/publish')
    def publish_draft(self, request, pk=None, slug=None):
        """Publish a draft product"""
        student = require_student_profile(request.user)
        product_lookup = {'id': pk} if pk is not None else {'slug': slug}
        product = get_object_or_404(
            Product,
            **product_lookup,
            student=student,
            is_draft=True
        )

        # Validate that the product has all required fields for publishing
        validation_data = {
            'title': product.title,
            'description': product.description,
            'price': product.price,
            'category': product.category.id if product.category else None,
            'condition': product.condition,
            'stock': product.stock
        }

        validator = ProductValidationSerializer(data=validation_data)
        if validator.is_valid():
            validation_result = validator.validated_data
            if validation_result['is_valid']:
                # Publish the product
                product.is_draft = False
                product.save()

                # Clear caches
                invalidate_product_cache(slug=product.slug, product_id=product.pk)

                return Response(
                    ProductDetailSerializer(product, context={'request': request}).data,
                    status=status.HTTP_200_OK
                )
            else:
                return Response({
                    'error': 'Product validation failed',
                    'validation_errors': validation_result['errors']
                }, status=status.HTTP_400_BAD_REQUEST)
        else:
            return Response({
                'error': 'Product validation failed',
                'validation_errors': validator.errors
            }, status=status.HTTP_400_BAD_REQUEST)


    @action(detail=False, methods=['post'], url_path='upload-image')
    def upload_image(self, request):
        """Upload product image"""
        serializer = ImageUploadSerializer(data=request.data)
        if serializer.is_valid():
            image = serializer.validated_data['image']

            # Create a temporary product to save the image
            # Resolve the profile first: a missing Student row is a 403.
            require_student_profile(request.user)

            # Save the image to media directory
            import os
            import uuid

            from django.core.files.base import ContentFile
            from django.core.files.storage import default_storage

            # Generate unique filename
            file_extension = os.path.splitext(image.name)[1]
            unique_filename = f"product_images/{uuid.uuid4()}{file_extension}"

            # Save the file
            file_path = default_storage.save(unique_filename, ContentFile(image.read()))
            file_url = default_storage.url(file_path)

            # Return the URL
            return Response({
                'url': request.build_absolute_uri(file_url)
            }, status=status.HTTP_201_CREATED)


        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['delete'], url_path='delete-image')
    def delete_image(self, request):
        """Delete product image"""
        image_url = request.data.get('image_url')
        if not image_url:
            return Response(
                {'error': 'image_url is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            from posixpath import normpath
            from urllib.parse import urlparse

            from django.core.files.storage import default_storage

            # Extract file path from URL
            parsed_url = urlparse(image_url)
            file_path = normpath(parsed_url.path.lstrip('/'))

            if file_path.startswith('media/'):
                file_path = file_path[6:]

            # Only product images owned by the requesting seller may be
            # removed. This also rejects traversal and unrelated storage keys.
            if (
                file_path == '..'
                or file_path.startswith('../')
                or not file_path.startswith('product_images/')
                or not Product.objects.filter(
                    student__user=request.user,
                    image=file_path,
                ).exists()
            ):
                return Response(
                    {'error': 'Image not found'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Delete the file if it exists
            if default_storage.exists(file_path):
                default_storage.delete(file_path)
                return Response(status=status.HTTP_204_NO_CONTENT)
            else:
                return Response(
                    {'error': 'Image not found'},
                    status=status.HTTP_404_NOT_FOUND
                )

        except Exception as e:
            logger.error(f"Error deleting image: {str(e)}")
            return Response(
                {'error': 'Failed to delete image'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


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
