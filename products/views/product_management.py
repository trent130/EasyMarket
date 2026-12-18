import logging

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from users.utils.profiles import require_student_profile

from ..models import Product, ProductVariant
from ..serializers import (
    ImageUploadSerializer,
    ProductBulkActionSerializer,
    ProductDetailSerializer,
    ProductDraftSerializer,
    ProductListSerializer,
    ProductValidationSerializer,
)
from .cache import (
    get_cache_key,
    invalidate_product_cache,
)

logger = logging.getLogger(__name__)


class ProductManagementMixin:
    """Seller-only write paths of ``ProductViewSet``: create/update/delete,
    stock, bulk actions, the draft workflow and image handling."""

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
