"""Admin dashboard views, split by endpoint family.

This used to be a single ``adminapp/views.py``. Names used by
``adminapp/urls.py`` and the tests are re-exported here so callers keep
working unchanged.
"""

from .analytics import analytics_dashboard, analytics_data
from .backups import create_backup, restore_backup
from .dashboard import (
    GroupDeleteView,
    GroupDetailView,
    GroupListView,
    StaffOrAdminRequiredMixin,
    UserDeleteView,
    UserDetailView,
    UserList,
    admin_home,
    assign_role,
    dashboard_data,
    group_permissions,
    is_staff_or_admin,
    staff_or_admin_required,
    user_activity_logs,
    user_permissions,
)
from .orders import admin_orders_list
from .products import admin_products_list, remove_product
from .reports import handle_report, reports_list
from .system import audit_logs_list, system_health, system_settings
from .users import (
    activate_user,
    admin_user_detail,
    admin_users_list,
    suspend_user,
    update_user_status,
)
from .verification import (
    download_verification_document,
    handle_verification_request,
    verification_requests_list,
)

__all__ = [
    'GroupDeleteView',
    'GroupDetailView',
    'GroupListView',
    'StaffOrAdminRequiredMixin',
    'UserDeleteView',
    'UserDetailView',
    'UserList',
    'activate_user',
    'admin_home',
    'admin_orders_list',
    'admin_products_list',
    'admin_user_detail',
    'admin_users_list',
    'analytics_dashboard',
    'analytics_data',
    'assign_role',
    'audit_logs_list',
    'create_backup',
    'dashboard_data',
    'download_verification_document',
    'group_permissions',
    'handle_report',
    'handle_verification_request',
    'is_staff_or_admin',
    'remove_product',
    'reports_list',
    'restore_backup',
    'staff_or_admin_required',
    'suspend_user',
    'system_health',
    'system_settings',
    'update_user_status',
    'user_activity_logs',
    'user_permissions',
    'verification_requests_list',
]
