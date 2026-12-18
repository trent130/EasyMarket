from datetime import timedelta

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import Group, Permission
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import DeleteView, DetailView, ListView
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from orders.models import Order
from products.models import Product
from users.permissions import IsAppAdmin, TwoFactorVerified, is_admin_user

from ..forms import UserRoleForm
from ..models import Report, VerificationRequest
from ..serializers import (
    AdminDashboardSerializer,
    AdminRecentOrderSerializer,
    AdminUserSerializer,
)

CustomUser = get_user_model()


def is_staff_or_admin(user):
    """HTML dashboard guard: app admins with an active account."""
    return is_admin_user(user) and user.is_active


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


@api_view(['GET'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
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
