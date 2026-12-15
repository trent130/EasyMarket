from rest_framework import permissions


def is_admin_user(user):
    """The single app-level definition of an admin account.

    The model role is the source of truth (``user_type == 'admin'``); legacy
    accounts that only carry ``is_staff`` keep working. Django's own admin
    site still requires ``is_staff`` separately.
    """
    return bool(
        user
        and user.is_authenticated
        and (user.is_staff or getattr(user, 'user_type', None) == 'admin')
    )


class IsAdmin(permissions.BasePermission):
    """Allow access only to admin users (see ``is_admin_user``)"""
    def has_permission(self, request, view):
        return is_admin_user(request.user)


class IsAppAdmin(permissions.BasePermission):
    """Allow access to app admins, whichever flag grants the role."""
    def has_permission(self, request, view):
        return is_admin_user(request.user)


class IsStudent(permissions.BasePermission):
    """Allow access only to student users"""
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated and request.user.user_type == 'student'


class IsCustomer(permissions.BasePermission):
    """Allow access only to customer users"""
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated and request.user.user_type == 'customer'


class IsStudentOrAdmin(permissions.BasePermission):
    """Allow access to students and admins (sellers)"""
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated and request.user.user_type in ['student', 'admin']


class IsOwnerOrAdmin(permissions.BasePermission):
    """Allow access to object owner or admin"""
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated

    def has_object_permission(self, request, view, obj):
        if is_admin_user(request.user):
            return True
        # Check if object has user or student field
        if hasattr(obj, 'user'):
            return obj.user == request.user
        if hasattr(obj, 'student'):
            # The reverse accessor is student_profile, not student.
            student = getattr(request.user, 'student_profile', None)
            if student is not None:
                return obj.student_id == student.id
        return False


# Management endpoints under /api/users/auth/2fa/ stay reachable with a
# pre-verification token so a user can finish setup, verify, disable 2FA or
# solve the login challenge. Shared by TwoFactorVerified and the JWT
# authentication class, which enforces the claim globally.
TWO_FACTOR_EXEMPT_PREFIXES = ('/api/users/auth/2fa/',)
TWO_FACTOR_REQUIRED = {'error': 'Two-factor authentication required', 'code': '2FA_REQUIRED'}


class TwoFactorVerified(permissions.BasePermission):
    """Require a per-login 2FA-verified token for accounts with 2FA enabled.

    The verified state lives in the access token's ``2fa`` claim (set only by
    the 2FA challenge endpoint), not in a global user flag. Management
    endpoints under /api/users/auth/2fa/ stay reachable so a user can finish
    setup, verify or disable 2FA.
    """
    message = TWO_FACTOR_REQUIRED
    exempt_prefixes = TWO_FACTOR_EXEMPT_PREFIXES

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            # Leave anonymous handling to IsAuthenticated.
            return True
        path = getattr(request, 'path_info', '') or ''
        if path.startswith(self.exempt_prefixes):
            return True
        if not user.two_factor_enabled:
            return True
        auth = getattr(request, 'auth', None)
        return bool(auth) and auth.get('2fa') is True
