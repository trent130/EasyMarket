from datetime import timedelta

from django.core.paginator import Paginator
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from orders.models import Order
from users.permissions import IsAppAdmin, TwoFactorVerified

from ..serializers import (
    AdminOrderSerializer,
)
from .common import _parse_pagination


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def admin_orders_list(request):
    """Get orders list with filtering and pagination"""
    try:
        queryset = Order.objects.all().order_by('-created_at')

        # Apply filters
        order_status = request.GET.get('status')
        payment_status = request.GET.get('payment_status')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')

        if order_status:
            queryset = queryset.filter(status=order_status)

        if payment_status == 'pending':
            queryset = queryset.filter(payment_status=False)
        elif payment_status == 'completed':
            queryset = queryset.filter(payment_status=True)
        elif payment_status == 'failed':
            # Assuming failed payments are those that are pending for too long
            failed_date = timezone.now() - timedelta(days=7)
            queryset = queryset.filter(
                payment_status=False,
                created_at__lt=failed_date
            )

        if start_date:
            queryset = queryset.filter(created_at__date__gte=start_date)

        if end_date:
            queryset = queryset.filter(created_at__date__lte=end_date)

        # Pagination
        pagination = _parse_pagination(request)
        if pagination is None:
            return Response(
                {'error': 'Invalid page or page_size'},
                status=status.HTTP_400_BAD_REQUEST
            )
        page, page_size = pagination

        paginator = Paginator(queryset, page_size)
        orders_page = paginator.get_page(page)

        serializer = AdminOrderSerializer(orders_page.object_list, many=True)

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
