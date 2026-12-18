import uuid

from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from users.models import Student
from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog
from ..serializers import (
    AdminUserCreateSerializer,
    AdminUserSerializer,
    AdminUserSummarySerializer,
    AdminUserUpdateSerializer,
)

CustomUser = get_user_model()


@api_view(['GET', 'POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def admin_users_list(request):
    """List users (GET) or create one (POST).

    POST body: ``{username, email, password, user_type, first_name?,
    last_name?}``. ``user_type`` is required and limited to
    customer/student/admin. Responds 201 with the compact user payload.
    """
    if request.method == 'POST':
        serializer = AdminUserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            user = serializer.save()
            AuditLog.objects.create(
                user=request.user,
                action='create',
                model_name='CustomUser',
                object_id=str(user.id),
                object_repr=str(user),
                changes={'username': user.username, 'user_type': user.user_type},
                ip_address=request.META.get('REMOTE_ADDR'),
            )
        return Response(
            AdminUserSummarySerializer(user).data,
            status=status.HTTP_201_CREATED,
        )

    try:
        queryset = CustomUser.objects.all().order_by('-date_joined')

        # Apply filters
        search = request.GET.get('search')
        user_type = request.GET.get('user_type')
        is_active = request.GET.get('is_active')

        if search:
            queryset = queryset.filter(
                Q(username__icontains=search) |
                Q(email__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search)
            )

        if user_type:
            queryset = queryset.filter(user_type=user_type)

        if is_active is not None:
            queryset = queryset.filter(is_active=is_active.lower() == 'true')

        status_filter = request.GET.get('status')
        if status_filter:
            status_map = {'active': True, 'suspended': False, 'inactive': False}
            if status_filter.lower() in status_map:
                queryset = queryset.filter(is_active=status_map[status_filter.lower()])

        # Sorting: only whitelisted fields reach order_by.
        sort_fields = {
            'username': 'username',
            'name': 'username',
            'email': 'email',
            'date_joined': 'date_joined',
            'created_at': 'date_joined',
            'user_type': 'user_type',
        }
        sort_by = request.GET.get('sort_by')
        if sort_by in sort_fields:
            sort_order = request.GET.get('sort_order', 'desc').lower()
            prefix = '-' if sort_order == 'desc' else ''
            queryset = queryset.order_by(f'{prefix}{sort_fields[sort_by]}', 'id')

        # Pagination
        try:
            page = int(request.GET.get('page', 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int(request.GET.get('page_size', 20))
        except (TypeError, ValueError):
            page_size = 20
        page = max(page, 1)
        page_size = max(page_size, 1)

        paginator = Paginator(queryset, page_size)
        users_page = paginator.get_page(page)

        serializer = AdminUserSerializer(users_page.object_list, many=True)

        return Response({
            'results': serializer.data,
            'total': paginator.count,
            'page': page,
            'total_pages': paginator.num_pages
        })

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


def _admin_mutation_error(target, requester, new_user_type, new_is_active):
    """Why a user change would lock admins out, or None when it is safe.

    Guards: nobody may deactivate or re-role themselves, and the ``admin``
    role must always keep at least one active holder.
    """
    if target == requester:
        if not new_is_active:
            return 'You cannot deactivate your own account.'
        if new_user_type != target.user_type:
            return 'You cannot change your own role.'
    if target.user_type == 'admin' and target.is_active:
        if not (new_user_type == 'admin' and new_is_active):
            other_admins = CustomUser.objects.filter(
                user_type='admin', is_active=True
            ).exclude(pk=target.pk)
            if not other_admins.exists():
                return 'Cannot remove the last active admin account.'
    return None


def _admin_change_target(user_id):
    """Fetch a user for an admin mutation, locking the rows the guards read.

    The target and every active admin row are locked in primary-key order,
    so two concurrent demotions cannot each observe the other as the
    remaining admin. Raises Http404 for an unknown or malformed id.
    """
    try:
        pk = uuid.UUID(str(user_id))
    except (TypeError, ValueError):
        raise Http404
    admin_pks = CustomUser.objects.filter(
        user_type='admin', is_active=True
    ).values('pk')
    list(
        CustomUser.objects.select_for_update()
        .filter(Q(pk=pk) | Q(pk__in=admin_pks))
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    return get_object_or_404(CustomUser, pk=pk)


@api_view(['GET', 'PATCH'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def admin_user_detail(request, pk):
    """Read (GET) or update (PATCH) a single user.

    PATCH accepts ``user_type``, ``is_active``, ``first_name`` and
    ``last_name``; unknown fields are rejected. Role policy: ``user_type``
    is the source of truth for admin access - promoting to admin grants
    ``is_staff``, demoting revokes ``is_staff`` (and ``is_superuser``, which
    this API never grants). You cannot deactivate or re-role your own
    account, and the admin role always keeps one active holder.
    """
    if request.method == 'GET':
        user = get_object_or_404(CustomUser, pk=pk)
        return Response(AdminUserSummarySerializer(user).data)

    serializer = AdminUserUpdateSerializer(data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    changes = dict(serializer.validated_data)

    with transaction.atomic():
        # Row locks so the last-admin check cannot race another update.
        user = _admin_change_target(pk)

        if 'user_type' in changes:
            # user_type is the single source of truth for admin access:
            # always re-derive is_staff from the final role (a createsuperuser
            # account starts as user_type='student' with is_staff=True), and
            # never leave a non-admin with superuser powers.
            changes['is_staff'] = changes['user_type'] == 'admin'
            if changes['user_type'] != 'admin' and user.is_superuser:
                changes['is_superuser'] = False

        error = _admin_mutation_error(
            user,
            request.user,
            changes.get('user_type', user.user_type),
            changes.get('is_active', user.is_active),
        )
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        if user == request.user:
            loses_access = (
                changes.get('is_staff') is False and user.is_staff
            ) or (
                changes.get('is_superuser') is False and user.is_superuser
            )
            if loses_access:
                return Response(
                    {'error': 'You cannot remove your own admin access.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        effective = {
            field: value
            for field, value in changes.items()
            if getattr(user, field) != value
        }
        if effective:
            for field, value in effective.items():
                setattr(user, field, value)
            user.save(update_fields=list(effective))

            AuditLog.objects.create(
                user=request.user,
                action='update',
                model_name='CustomUser',
                object_id=str(user.id),
                object_repr=str(user),
                changes=effective,
                ip_address=request.META.get('REMOTE_ADDR'),
            )

            if 'user_type' in effective:
                student = getattr(user, 'student_profile', None)
                if user.user_type == 'student':
                    if student is None:
                        Student.objects.create(user=user)
                elif student is not None and not student.products.exists():
                    # Products cascade from the profile, so only a bare
                    # profile is removed on demotion.
                    student.delete()

    return Response(AdminUserSummarySerializer(user).data)


@api_view(['PUT'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def update_user_status(request, user_id):
    """Update user status, enforcing the same lockout guards as the detail API."""
    try:
        new_status = request.data.get('status')

        if new_status not in ['active', 'inactive']:
            return Response(
                {'error': 'Invalid status'},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            user = _admin_change_target(user_id)

            error = _admin_mutation_error(
                user, request.user, user.user_type, new_status == 'active'
            )
            if error:
                return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

            user.is_active = new_status == 'active'
            user.save()

            # Log the action
            AuditLog.objects.create(
                user=request.user,
                action='update',
                model_name='CustomUser',
                object_id=str(user.id),
                object_repr=str(user),
                changes={'is_active': user.is_active},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        return Response({'message': 'User status updated successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def suspend_user(request, user_id):
    """Suspend a user, enforcing the same lockout guards as the detail API."""
    try:
        reason = request.data.get('reason', '')

        with transaction.atomic():
            user = _admin_change_target(user_id)

            error = _admin_mutation_error(user, request.user, user.user_type, False)
            if error:
                return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

            user.is_active = False
            user.save()

            # Log the action
            AuditLog.objects.create(
                user=request.user,
                action='suspend',
                model_name='CustomUser',
                object_id=str(user.id),
                object_repr=str(user),
                changes={'reason': reason, 'suspended_by': request.user.username},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        return Response({'message': 'User suspended successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def activate_user(request, user_id):
    """Activate a user"""
    try:
        with transaction.atomic():
            user = _admin_change_target(user_id)

            user.is_active = True
            user.save()

            # Log the action
            AuditLog.objects.create(
                user=request.user,
                action='activate',
                model_name='CustomUser',
                object_id=str(user.id),
                object_repr=str(user),
                changes={'activated_by': request.user.username},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        return Response({'message': 'User activated successfully'})

    except Http404:
        raise
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
