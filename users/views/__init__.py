"""User views, split by concern.

This used to be a single ``users/views.py``. Every name used by
``users/urls.py`` and the tests is re-exported here so callers keep working
unchanged.
"""

from .auth import signin, signup
from .email import resend_verification, verify_email
from .password import (
    RATE_LIMIT_MAX_REQUESTS,
    change_password,
    forgot_password,
    rate_limit,
    reset_password,
    send_password_reset_email,
)
from .profiles import (
    UserProfileViewSet,
    create_user_profile,
    get_current_user,
    security_questions,
    update_student_profile,
    user_settings,
    verify_security_questions,
)
from .sessions import list_sessions, signout, terminate_session
from .tokens import (
    CustomTokenObtainPairSerializer,
    CustomTokenObtainPairView,
    CustomTokenRefreshSerializer,
    CustomTokenRefreshView,
)
from .two_factor import (
    disable_2fa,
    enable_2fa,
    get_2fa_status,
    regenerate_backup_codes,
    two_factor_challenge,
    validate_backup_code,
    verify_2fa,
)

__all__ = [
    'CustomTokenObtainPairSerializer',
    'CustomTokenObtainPairView',
    'CustomTokenRefreshSerializer',
    'CustomTokenRefreshView',
    'RATE_LIMIT_MAX_REQUESTS',
    'UserProfileViewSet',
    'change_password',
    'create_user_profile',
    'disable_2fa',
    'enable_2fa',
    'forgot_password',
    'get_2fa_status',
    'get_current_user',
    'list_sessions',
    'rate_limit',
    'regenerate_backup_codes',
    'resend_verification',
    'reset_password',
    'security_questions',
    'send_password_reset_email',
    'signin',
    'signout',
    'signup',
    'terminate_session',
    'two_factor_challenge',
    'update_student_profile',
    'user_settings',
    'validate_backup_code',
    'verify_2fa',
    'verify_email',
    'verify_security_questions',
]
