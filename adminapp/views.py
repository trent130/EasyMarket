import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import psutil
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import DeleteView, DetailView, ListView
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from orders.models import Order, OrderItem
from products.models import Product
from users.models import Student
from users.permissions import TwoFactorVerified

from .forms import UserRoleForm
from .models import AuditLog, Report, SystemSettings, VerificationRequest
from .serializers import (
    AdminDashboardSerializer,
    AdminOrderSerializer,
    AdminProductSerializer,
    AdminRecentOrderSerializer,
    AdminUserCreateSerializer,
    AdminUserSerializer,
    AdminUserSummarySerializer,
    AdminUserUpdateSerializer,
    AnalyticsSerializer,
    AuditLogSerializer,
    ReportSerializer,
    SystemHealthSerializer,
    SystemSettingsSerializer,
    VerificationRequestSerializer,
)

CustomUser = get_user_model()


def _parse_pagination(request, default_page_size=20):
    """Parse page/page_size query params, clamping them to safe values.

    Returns (page, page_size), or None when either value is not an integer.
    """
    try:
        page = int(request.GET.get('page', 1))
        page_size = int(request.GET.get('page_size', default_page_size))
    except (TypeError, ValueError):
        return None
    return max(page, 1), max(page_size, 1)


def is_staff_or_admin(user):
    return (
        user.is_authenticated
        and user.is_active
        and (user.is_staff or getattr(user, 'user_type', None) == 'admin')
    )


staff_or_admin_required = user_passes_test(is_staff_or_admin)


class StaffOrAdminRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return is_staff_or_admin(self.request.user)


class UserList(StaffOrAdminRequiredMixin, ListView):
    model = CustomUser
    template_name = 'pages/adminapp/user_list.html'


class UserDetailView(StaffOrAdminRequiredMixin, DetailView):
    model = CustomUser
    template_name = 'pages/adminapp/user_detail.html'


class UserDeleteView(StaffOrAdminRequiredMixin, DeleteView):
    model = CustomUser
    template_name = 'pages/adminapp/user_delete.html'
    success_url = reverse_lazy('user_list')


@staff_or_admin_required
def assign_role(request, user_id):
    user = get_object_or_404(CustomUser, id=user_id)
    if request.method == 'POST':
        form = UserRoleForm(request.POST)
        if form.is_valid():
            group_name = form.cleaned_data['role']
            group = Group.objects.get(name=group_name)
            user.groups.clear()
            user.groups.add(group)
            return redirect('user_detail', pk=user_id)
    else:
        form = UserRoleForm()
    return render(request, 'pages/adminapp/assign_role.html', {'form': form})


class GroupListView(StaffOrAdminRequiredMixin, ListView):
    model = Group
    template_name = 'pages/adminapp/group_list.html'


class GroupDetailView(StaffOrAdminRequiredMixin, DetailView):
    model = Group
    template_name = 'pages/adminapp/group_detail.html'


class GroupDeleteView(StaffOrAdminRequiredMixin, DeleteView):
    model = Group
    template_name = 'pages/adminapp/group_delete.html'
    success_url = reverse_lazy('group_list')


@staff_or_admin_required
def user_activity_logs(request):
    logs = LogEntry.objects.all().order_by('-action_time')[:10]
    return render(request, 'pages/adminapp/user_activity_logs.html', {'logs': logs})


@staff_or_admin_required
def user_permissions(request, user_id):
    user = get_object_or_404(CustomUser, id=user_id)
    permissions = Permission.objects.filter(user=user)
    return render(request, 'pages/adminapp/user_permissions.html', {'user': user, 'permissions': permissions})


@staff_or_admin_required
def group_permissions(request, group_id):
    group = get_object_or_404(Group, id=group_id)
    permissions = Permission.objects.filter(group=group)
    return render(request, 'pages/adminapp/group_permissions.html', {'group': group, 'permissions': permissions})


@staff_or_admin_required
def admin_home(request):
    return render(request, 'pages/adminapp/admin_home.html')


# API Views for Admin Dashboard

@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
def dashboard_data(request):
    """Get admin dashboard statistics.

    ``active_users`` counts non-deactivated accounts holding a live session
    created or refreshed in the last 30 days (``UserSession.last_active`` is
    written at login and on refresh rotation) - a real activity metric rather
    than the hardcoded 0 the dashboard used to show.
    """
    try:
        # Calculate date ranges
        today = timezone.now().date()
        last_7_days = today - timedelta(days=7)

        # Basic statistics
        total_users = CustomUser.objects.count()
        total_products = Product.objects.count()
        total_orders = Order.objects.count()
        total_revenue = Order.objects.filter(
            payment_status=True
        ).aggregate(total=Sum('total_amount'))['total'] or 0

        # Counted from the whole table, not from the capped recent list.
        pending_orders = Order.objects.filter(status='pending').count()

        # Active users: non-deactivated accounts holding a live session
        # created or refreshed in the last 30 days. last_active is written at
        # login and on refresh rotation; revoked sessions are is_active=False.
        active_since = timezone.now() - timedelta(days=30)
        active_users = CustomUser.objects.filter(
            is_active=True,
            user_sessions__is_active=True,
            user_sessions__last_active__gte=active_since,
        ).distinct().count()

        pending_verifications = VerificationRequest.objects.filter(
            status='pending'
        ).count()
        pending_reports = Report.objects.filter(status='pending').count()

        # Recent users (last 7 days)
        recent_users = CustomUser.objects.filter(
            date_joined__gte=last_7_days
        ).order_by('-date_joined')[:5]

        # Recent orders (last 7 days)
        recent_orders = Order.objects.filter(
            created_at__gte=last_7_days
        ).select_related('user').order_by('-created_at')[:5]

        # Revenue chart data (last 30 days)
        revenue_chart = []
        for i in range(30):
            date = today - timedelta(days=i)
            daily_revenue = Order.objects.filter(
                created_at__date=date,
                payment_status=True
            ).aggregate(total=Sum('total_amount'))['total'] or 0
            revenue_chart.append({
                'date': date.strftime('%Y-%m-%d'),
                'revenue': float(daily_revenue)
            })

        # User growth chart (last 30 days)
        user_growth_chart = []
        for i in range(30):
            date = today - timedelta(days=i)
            daily_users = CustomUser.objects.filter(
                date_joined__date=date
            ).count()
            user_growth_chart.append({
                'date': date.strftime('%Y-%m-%d'),
                'users': daily_users
            })

        dashboard_data = {
            'total_users': total_users,
            'total_products': total_products,
            'total_orders': total_orders,
            'total_revenue': total_revenue,
            'pending_verifications': pending_verifications,
            'pending_reports': pending_reports,
            'pending_orders': pending_orders,
            'active_users': active_users,
            'recent_users': AdminUserSerializer(recent_users, many=True).data,
            'recent_orders': AdminRecentOrderSerializer(recent_orders, many=True).data,
            'revenue_chart': revenue_chart,
            'user_growth_chart': user_growth_chart
        }

        serializer = AdminDashboardSerializer(dashboard_data)
        return Response(serializer.data)

    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET', 'POST'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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


@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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


@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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


@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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


@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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
@permission_classes([IsAdminUser, TwoFactorVerified])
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


_BACKUP_ID_RE = re.compile(r'^[0-9A-Za-z_]+$')

# A full database dump contains every user's data, so backups live under the
# private media prefix: they are never served publicly and only the admin API
# can read them back.
def _backup_dir():
    return Path(settings.MEDIA_ROOT) / settings.MEDIA_PRIVATE_PREFIX / 'backups'


def _backup_path(backup_id):
    """Resolve a backup id, rejecting anything that could escape the dir."""
    if not _BACKUP_ID_RE.fullmatch(backup_id or ''):
        raise Http404
    return _backup_dir() / f'{backup_id}.json'


@api_view(['POST'])
@permission_classes([IsAdminUser, TwoFactorVerified])
def create_backup(request):
    """Write a JSON dump of the database into the private media storage."""
    backup_id = f"backup_{timezone.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    backup_dir = _backup_dir()
    path = backup_dir / f'{backup_id}.json'
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with path.open('w', encoding='utf-8') as dump:
            call_command(
                'dumpdata',
                # Recreated by migrate/post_migrate on restore; dumping them
                # would collide with the rows already in the database.
                exclude=['contenttypes', 'auth.permission', 'sessions', 'admin.logentry'],
                indent=2,
                stdout=dump,
            )
    except Exception as e:
        path.unlink(missing_ok=True)
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    AuditLog.objects.create(
        user=request.user,
        action='create',
        model_name='Backup',
        object_id=backup_id,
        object_repr=f"System Backup {backup_id}",
        changes={'created_by': request.user.username},
        ip_address=request.META.get('REMOTE_ADDR')
    )

    return Response({
        'message': 'Backup created successfully',
        'backup_id': backup_id,
        'created_at': timezone.now().isoformat(),
        'size': path.stat().st_size,
    })


@api_view(['POST'])
@permission_classes([IsAdminUser, TwoFactorVerified])
def restore_backup(request, backup_id):
    """Restore a backup written by create_backup (JSON dumpdata fixture)."""
    path = _backup_path(backup_id)
    if not path.is_file():
        return Response(
            {'error': f'Backup {backup_id} not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    try:
        call_command('loaddata', str(path), verbosity=0)
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    AuditLog.objects.create(
        user=request.user,
        action='import',
        model_name='Backup',
        object_id=backup_id,
        object_repr=f"System Backup Restore {backup_id}",
        changes={'restored_by': request.user.username},
        ip_address=request.META.get('REMOTE_ADDR')
    )

    return Response({
        'message': f'Backup {backup_id} restored successfully',
        'restored_at': timezone.now().isoformat()
    })


@api_view(['GET'])
@permission_classes([IsAdminUser, TwoFactorVerified])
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
