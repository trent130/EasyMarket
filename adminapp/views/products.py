
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from products.models import Product
from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog, Report
from ..serializers import (
    AdminProductSerializer,
)
from .common import _parse_pagination


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def admin_products_list(request):
    """Get products list with filtering and pagination"""
    try:
        queryset = Product.objects.all().order_by('-created_at')

        # Apply filters
        search = request.GET.get('search')
        category = request.GET.get('category')
        product_status = request.GET.get('status')

        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) |
                Q(description__icontains=search) |
                Q(student__user__username__icontains=search)
            )

        if category:
            queryset = queryset.filter(category__slug=category)

        if product_status == 'active':
            queryset = queryset.filter(is_active=True)
        elif product_status == 'suspended':
            queryset = queryset.filter(is_active=False)
        elif product_status == 'reported':
            reported_product_ids = Report.objects.filter(
                report_type='product',
                status='pending'
            ).values_list('object_id', flat=True)
            # object_id is a text column (the report target is generic).
            # PostgreSQL refuses to compare it with the integer product id,
            # and a non-numeric id could never match a product anyway.
            queryset = queryset.filter(
                id__in=[
                    int(object_id)
                    for object_id in reported_product_ids
                    if str(object_id).isdigit()
                ]
            )

        # Pagination
        pagination = _parse_pagination(request)
        if pagination is None:
            return Response(
                {'error': 'Invalid page or page_size'},
                status=status.HTTP_400_BAD_REQUEST
            )
        page, page_size = pagination

        paginator = Paginator(queryset, page_size)
        products_page = paginator.get_page(page)

        serializer = AdminProductSerializer(products_page.object_list, many=True)

        return Response({
            'results': serializer.data,
            'total': paginator.count,
            'page': page
        })

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def remove_product(request, product_id):
    """Remove/suspend a product"""
    try:
        product = get_object_or_404(Product, id=product_id)
        reason = request.data.get('reason', '')

        product.is_active = False
        product.save()

        # Log the action
        AuditLog.objects.create(
            user=request.user,
            action='delete',
            model_name='Product',
            object_id=str(product.id),
            object_repr=str(product),
            changes={'reason': reason, 'removed_by': request.user.username},
            ip_address=request.META.get('REMOTE_ADDR')
        )

        return Response({'message': 'Product removed successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
