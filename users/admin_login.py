"""Lockout-protected login for the Django admin.

``AdminSite.login`` authenticates through ``AdminAuthenticationForm`` ->
``django.contrib.auth.authenticate()`` and never consulted the cache-backed
lockout the JWT endpoints share, so staff passwords could be guessed at
``/admin/login/`` even while the API had locked the account. The view below
wraps the stock admin login and applies the same per-account and per-IP
failure accounting, on the same cache keys and failing closed on a cache
outage like every other auth entrypoint.
"""
from django.contrib import admin
from django.http import HttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect

from .utils.lockout import (
    account_lockout_key,
    clear_failures,
    is_locked_out,
    lockout_key,
    record_failure,
)
from .utils.security_cache import AuthBackendUnavailable

LOCKOUT_MESSAGE = 'Too many failed attempts. Try again later.'


def ip_lockout_key(request):
    """Lockout key for the client IP alone, shared by every identifier.

    Account buckets are already scoped to one IP (``lockout_key`` embeds it),
    so rotating the identifier would otherwise spread failures over unlimited
    buckets. This one caps the total guessing from a single IP.
    """
    return lockout_key(request, 'ip')


def _refusal(message, status):
    return HttpResponse(message, status=status, content_type='text/plain')


@csrf_protect
@never_cache
def admin_login(request, extra_context=None):
    """Serve the admin login page with the shared auth lockout applied."""
    if request.method != 'POST':
        return admin.site.login(request, extra_context)

    account_key = account_lockout_key(request, request.POST.get('username', ''))
    ip_key = ip_lockout_key(request)
    try:
        if is_locked_out(account_key) or is_locked_out(ip_key):
            return _refusal(LOCKOUT_MESSAGE, 429)

        response = admin.site.login(request, extra_context)
        if response.status_code == 302:
            # A correct password for a 2FA account is only the first factor:
            # keep the bucket for the session challenge, exactly like the API.
            if not getattr(request.user, 'two_factor_enabled', False):
                clear_failures(account_key)
                clear_failures(ip_key)
        else:
            record_failure(account_key)
            record_failure(ip_key)
    except AuthBackendUnavailable:
        return _refusal(
            'Authentication is temporarily unavailable. Try again later.', 503
        )
    return response
