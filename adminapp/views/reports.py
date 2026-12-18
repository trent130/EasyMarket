
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog, Report
from ..serializers import (
    ReportSerializer,
)
from .common import _parse_pagination


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def reports_list(request):
    """Get reports list with filtering and pagination"""
    try:
        queryset = Report.objects.all().order_by('-created_at')

        # Apply filters
        report_type = request.GET.get('type')
        report_status = request.GET.get('status')

        if report_type:
            queryset = queryset.filter(report_type=report_type)

        if report_status:
            queryset = queryset.filter(status=report_status)

        # Pagination
        pagination = _parse_pagination(request)
        if pagination is None:
            return Response(
                {'error': 'Invalid page or page_size'},
                status=status.HTTP_400_BAD_REQUEST
            )
        page, page_size = pagination

        paginator = Paginator(queryset, page_size)
        reports_page = paginator.get_page(page)

        serializer = ReportSerializer(reports_page.object_list, many=True)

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
def handle_report(request, report_id, action):
    """Handle report (resolve/dismiss)"""
    try:
        report = get_object_or_404(Report, id=report_id)
        notes = request.data.get('notes', '')

        if action not in ['resolve', 'dismiss']:
            return Response(
                {'error': 'Invalid action'},
                status=status.HTTP_400_BAD_REQUEST
            )

        report.status = 'resolved' if action == 'resolve' else 'dismissed'
        report.admin_notes = notes
        report.handled_by = request.user
        report.resolved_at = timezone.now()
        report.save()

        # Log the action
        AuditLog.objects.create(
            user=request.user,
            action=action,
            model_name='Report',
            object_id=str(report.id),
            object_repr=str(report),
            changes={'action': action, 'notes': notes},
            ip_address=request.META.get('REMOTE_ADDR')
        )

        return Response({'message': f'Report {action}d successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
