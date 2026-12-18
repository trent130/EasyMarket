from pathlib import Path

from django.core.paginator import Paginator
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog, VerificationRequest
from ..serializers import (
    VerificationRequestSerializer,
)
from .common import _parse_pagination


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def verification_requests_list(request):
    """Get verification requests with filtering and pagination"""
    try:
        queryset = VerificationRequest.objects.all().order_by('-submitted_at')

        # Apply filters
        request_status = request.GET.get('status')
        if request_status:
            queryset = queryset.filter(status=request_status)

        # Pagination
        pagination = _parse_pagination(request)
        if pagination is None:
            return Response(
                {'error': 'Invalid page or page_size'},
                status=status.HTTP_400_BAD_REQUEST
            )
        page, page_size = pagination

        paginator = Paginator(queryset, page_size)
        requests_page = paginator.get_page(page)

        serializer = VerificationRequestSerializer(requests_page.object_list, many=True)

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
def download_verification_document(request, request_id):
    """Staff-only download of a verification document.

    Verification documents live under the private media prefix, which is
    never served directly; this view is the only way to read them.
    """
    verification_request = get_object_or_404(VerificationRequest, id=request_id)
    document = verification_request.document_file
    if not document:
        raise Http404
    try:
        document.open('rb')
    except OSError:
        # Missing file or unreadable storage: don't leak details, 404.
        raise Http404
    filename = f"verification-{verification_request.id}{Path(document.name).suffix.lower()}"
    response = FileResponse(document, as_attachment=True, filename=filename)
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def handle_verification_request(request, request_id, action):
    """Handle verification request (approve/reject)"""
    try:
        verification_request = get_object_or_404(VerificationRequest, id=request_id)
        reason = request.data.get('reason', '')

        if action not in ['approve', 'reject']:
            return Response(
                {'error': 'Invalid action'},
                status=status.HTTP_400_BAD_REQUEST
            )

        verification_request.status = 'approved' if action == 'approve' else 'rejected'
        verification_request.admin_notes = reason
        verification_request.reviewed_by = request.user
        verification_request.reviewed_at = timezone.now()
        verification_request.save()

        # Log the action
        AuditLog.objects.create(
            user=request.user,
            action=action,
            model_name='VerificationRequest',
            object_id=str(verification_request.id),
            object_repr=str(verification_request),
            changes={'action': action, 'reason': reason},
            ip_address=request.META.get('REMOTE_ADDR')
        )

        return Response({'message': f'Verification request {action}d successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
