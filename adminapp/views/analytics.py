from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from orders.models import Order, OrderItem
from users.permissions import IsAppAdmin, TwoFactorVerified

from ..serializers import (
    AnalyticsSerializer,
)

CustomUser = get_user_model()


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def analytics_data(request):
    """Get analytics data"""
    try:
        metric = request.GET.get('metric', 'users')
        period = request.GET.get('period', 'month')
        start_date = request.GET.get('start_date')

        # Calculate date range
        today = timezone.now().date()
        if period == 'day':
            date_range = today - timedelta(days=30)
        elif period == 'week':
            date_range = today - timedelta(weeks=12)
        elif period == 'month':
            date_range = today - timedelta(days=365)
        else:
            date_range = today - timedelta(days=30)

        if start_date:
            try:
                date_range = datetime.strptime(start_date, '%Y-%m-%d').date()
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid start_date, expected YYYY-MM-DD'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Generate analytics data based on metric
        data = []
        total = 0

        if metric == 'users':
            queryset = CustomUser.objects.filter(date_joined__date__gte=date_range)
            total = queryset.count()

            # Group by period
            for i in range(30 if period == 'day' else 12):
                if period == 'day':
                    date = today - timedelta(days=i)
                    count = queryset.filter(date_joined__date=date).count()
                else:
                    date = today - timedelta(weeks=i)
                    count = queryset.filter(date_joined__date__gte=date - timedelta(days=7)).count()

                data.append({
                    'date': date.strftime('%Y-%m-%d'),
                    'value': count
                })

        elif metric == 'orders':
            queryset = Order.objects.filter(created_at__date__gte=date_range)
            total = queryset.count()

            for i in range(30 if period == 'day' else 12):
                if period == 'day':
                    date = today - timedelta(days=i)
                    count = queryset.filter(created_at__date=date).count()
                else:
                    date = today - timedelta(weeks=i)
                    count = queryset.filter(created_at__date__gte=date - timedelta(days=7)).count()

                data.append({
                    'date': date.strftime('%Y-%m-%d'),
                    'value': count
                })

        elif metric == 'revenue':
            queryset = Order.objects.filter(
                created_at__date__gte=date_range,
                payment_status=True
            )
            total_revenue = queryset.aggregate(total=Sum('total_amount'))['total'] or 0
            total = float(total_revenue)

            for i in range(30 if period == 'day' else 12):
                if period == 'day':
                    date = today - timedelta(days=i)
                    revenue = queryset.filter(created_at__date=date).aggregate(
                        total=Sum('total_amount')
                    )['total'] or 0
                else:
                    date = today - timedelta(weeks=i)
                    revenue = queryset.filter(
                        created_at__date__gte=date - timedelta(days=7)
                    ).aggregate(total=Sum('total_amount'))['total'] or 0

                data.append({
                    'date': date.strftime('%Y-%m-%d'),
                    'value': float(revenue)
                })

        # Calculate growth rate (simplified)
        growth_rate = 0.0
        if len(data) >= 2:
            current = sum(item['value'] for item in data[:7])  # Last week
            previous = sum(item['value'] for item in data[7:14])  # Previous week
            if previous > 0:
                growth_rate = ((current - previous) / previous) * 100

        analytics_data = {
            'metric': metric,
            'period': period,
            'data': data,
            'total': total,
            'growth_rate': growth_rate
        }

        serializer = AnalyticsSerializer(analytics_data)
        return Response(serializer.data)

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def analytics_dashboard(request):
    """Comprehensive analytics for the dashboard charts."""
    try:
        period = request.GET.get('period', 'month')
        today = timezone.now().date()

        if period == 'week':
            days = 7
            label_fmt = '%a'
        elif period == 'year':
            days = 365
            label_fmt = '%b'
        else:
            days = 30
            label_fmt = '%d %b'

        start_date = today - timedelta(days=days)
        prev_start = start_date - timedelta(days=days)

        # Sales time-series
        sales_data = []
        if period == 'year':
            from django.db.models.functions import TruncMonth
            monthly = (
                Order.objects.filter(created_at__date__gte=start_date, payment_status=True)
                .annotate(month=TruncMonth('created_at'))
                .values('month')
                .annotate(revenue=Sum('total_amount'), orders=Count('id'))
                .order_by('month')
            )
            for entry in monthly:
                rev = float(entry['revenue'] or 0)
                sales_data.append({
                    'name': entry['month'].strftime('%b'),
                    'sales': rev,
                    # No cost data is recorded anywhere, so profit is unknown
                    # rather than revenue times an invented margin.
                    'profit': None,
                    'orders': entry['orders'],
                })
        else:
            for i in range(days - 1, -1, -1):
                date = today - timedelta(days=i)
                day_qs = Order.objects.filter(created_at__date=date, payment_status=True)
                rev = float(day_qs.aggregate(total=Sum('total_amount'))['total'] or 0)
                sales_data.append({
                    'name': date.strftime(label_fmt),
                    'sales': rev,
                    'profit': None,  # no cost data is recorded
                    'orders': day_qs.count(),
                })

        # Category breakdown
        category_data = []
        try:
            total_items = OrderItem.objects.filter(
                order__created_at__date__gte=start_date,
                order__payment_status=True,
            ).count()
            if total_items > 0:
                cat_counts = (
                    OrderItem.objects.filter(
                        order__created_at__date__gte=start_date,
                        order__payment_status=True,
                    )
                    .values('product__category__name')
                    .annotate(count=Count('id'))
                    .order_by('-count')[:6]
                )
                for entry in cat_counts:
                    name = entry['product__category__name'] or 'Other'
                    category_data.append({
                        'name': name,
                        'value': round(entry['count'] / total_items * 100, 1),
                    })
        except Exception:
            pass

        # Customer type breakdown
        customer_data = []
        total_active = CustomUser.objects.filter(is_active=True).count()
        if total_active > 0:
            for entry in CustomUser.objects.filter(is_active=True).values('user_type').annotate(count=Count('id')):
                customer_data.append({
                    'name': (entry['user_type'] or 'unknown').capitalize(),
                    'value': round(entry['count'] / total_active * 100, 1),
                })

        # Current and previous period metrics
        current_qs = Order.objects.filter(created_at__date__gte=start_date, payment_status=True)
        prev_qs = Order.objects.filter(
            created_at__date__gte=prev_start,
            created_at__date__lt=start_date,
            payment_status=True,
        )

        current_count = current_qs.count()
        current_rev = float(current_qs.aggregate(total=Sum('total_amount'))['total'] or 0)
        prev_count = prev_qs.count()
        prev_rev = float(prev_qs.aggregate(total=Sum('total_amount'))['total'] or 0)

        aov = current_rev / current_count if current_count else 0
        prev_aov = prev_rev / prev_count if prev_count else 0
        aov_change = ((aov - prev_aov) / prev_aov * 100) if prev_aov else None

        total_users = CustomUser.objects.count()
        conv_rate = (current_count / total_users * 100) if total_users else 0
        prev_conv = (prev_count / total_users * 100) if total_users else 0
        conv_change = conv_rate - prev_conv

        # Customer lifetime value: all-time paid revenue per customer who
        # has ever paid. It is a historical average, not a prediction. Guest
        # orders are excluded from both numerator and denominator.
        paid_orders = Order.objects.filter(payment_status=True, user__isnull=False)
        paying_users = paid_orders.values('user').distinct().count()
        lifetime_revenue = float(
            paid_orders.aggregate(total=Sum('total_amount'))['total'] or 0
        )
        clv = lifetime_revenue / paying_users if paying_users else 0

        # Change in that average attributable to this period: the same
        # average computed without this period's paid orders is the baseline.
        # None when there is no baseline to compare against.
        prior_paid = paid_orders.exclude(created_at__date__gte=start_date)
        prior_paying = prior_paid.values('user').distinct().count()
        prior_revenue = float(
            prior_paid.aggregate(total=Sum('total_amount'))['total'] or 0
        )
        prior_clv = prior_revenue / prior_paying if prior_paying else 0
        clv_change = ((clv - prior_clv) / prior_clv * 100) if prior_clv else None

        return Response({
            'sales_data': sales_data,
            'category_data': category_data,
            'customer_data': customer_data,
            'metrics': {
                'average_order_value': round(aov, 2),
                'aov_change': round(aov_change, 1) if aov_change is not None else None,
                'conversion_rate': round(conv_rate, 1),
                'conversion_change': round(conv_change, 1),
                # No marketing spend is recorded anywhere in the system, so
                # acquisition cost cannot be measured; null marks it as
                # unknown instead of presenting an invented 0.
                'customer_acquisition_cost': None,
                'cac_change': None,
                'customer_lifetime_value': round(clv, 2),
                'clv_change': round(clv_change, 1) if clv_change is not None else None,
            },
        })

    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
