from datetime import timedelta

import psutil
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.paginator import Paginator
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog, SystemSettings
from ..serializers import (
    AuditLogSerializer,
    SystemHealthSerializer,
    SystemSettingsSerializer,
)
from .common import _parse_pagination

CustomUser = get_user_model()


@api_view(['GET', 'PUT'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def system_settings(request):
    """Get or update system settings"""
    try:
        settings_obj, created = SystemSettings.objects.get_or_create(id=1)

        if request.method == 'GET':
            serializer = SystemSettingsSerializer(settings_obj)
            return Response(serializer.data)

        elif request.method == 'PUT':
            serializer = SystemSettingsSerializer(settings_obj, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()

                # Log the action
                AuditLog.objects.create(
                    user=request.user,
                    action='update',
                    model_name='SystemSettings',
                    object_id=str(settings_obj.id),
                    object_repr=str(settings_obj),
                    changes=request.data,
                    ip_address=request.META.get('REMOTE_ADDR')
                )

                return Response(serializer.data)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def audit_logs_list(request):
    """Get audit logs with filtering and pagination"""
    try:
        queryset = AuditLog.objects.all().order_by('-timestamp')

        # Apply filters
        user_id = request.GET.get('user_id')
        action = request.GET.get('action')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')

        if user_id:
            queryset = queryset.filter(user_id=user_id)

        if action:
            queryset = queryset.filter(action=action)

        if start_date:
            queryset = queryset.filter(timestamp__date__gte=start_date)

        if end_date:
            queryset = queryset.filter(timestamp__date__lte=end_date)

        # Pagination
        pagination = _parse_pagination(request, default_page_size=50)
        if pagination is None:
            return Response(
                {'error': 'Invalid page or page_size'},
                status=status.HTTP_400_BAD_REQUEST
            )
        page, page_size = pagination

        paginator = Paginator(queryset, page_size)
        logs_page = paginator.get_page(page)

        serializer = AuditLogSerializer(logs_page.object_list, many=True)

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


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def system_health(request):
    """Get system health information"""
    try:
        # Database status
        try:
            CustomUser.objects.count()
            database_status = "healthy"
        except Exception:
            database_status = "error"

        # Cache status: round-trip a value through the configured backend
        # (Redis in production, locmem in development).
        try:
            cache.set('admin_health_check', 'ok', 5)
            cache_status = (
                'healthy' if cache.get('admin_health_check') == 'ok' else 'error'
            )
        except Exception:
            cache_status = 'error'

        # Storage usage
        try:
            disk_usage = psutil.disk_usage('/')
            storage_usage = {
                'total': disk_usage.total,
                'used': disk_usage.used,
                'free': disk_usage.free,
                'percentage': (disk_usage.used / disk_usage.total) * 100
            }
        except Exception:
            storage_usage = {'error': 'Unable to get disk usage'}

        # Memory usage
        try:
            memory = psutil.virtual_memory()
            memory_usage = {
                'total': memory.total,
                'used': memory.used,
                'free': memory.available,
                'percentage': memory.percent
            }
        except Exception:
            memory_usage = {'error': 'Unable to get memory usage'}

        # Active users (last 24 hours)
        yesterday = timezone.now() - timedelta(days=1)
        active_users = CustomUser.objects.filter(last_login__gte=yesterday).count()

        # System load
        try:
            system_load = psutil.getloadavg()[0] if hasattr(psutil, 'getloadavg') else 0.0
        except Exception:
            system_load = 0.0

        # Uptime (simplified)
        try:
            uptime_seconds = psutil.boot_time()
            uptime = str(timezone.now() - timezone.datetime.fromtimestamp(uptime_seconds))
        except Exception:
            uptime = "Unknown"

        health_data = {
            'database_status': database_status,
            'cache_status': cache_status,
            'storage_usage': storage_usage,
            'memory_usage': memory_usage,
            'active_users': active_users,
            'system_load': system_load,
            'uptime': uptime
        }

        serializer = SystemHealthSerializer(health_data)
        return Response(serializer.data)

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
