"""Session-based 2FA gate for the Django admin and the HTML admin pages.

The JWT API enforces 2FA through ``users.permissions.TwoFactorVerified`` (the
access token carries a ``2fa`` claim). Requests authenticated by a Django
session never pass through DRF permissions, so ``/admin/`` and
``/api/admin/web/*`` need their own gate: a password login alone must not
reach them once 2FA is enabled.
"""
from urllib.parse import urlencode

from django import forms
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from ..utils.lockout import (
    clear_failures,
    is_locked_out,
    record_failure,
    user_lockout_key,
)
from ..utils.security_cache import AuthBackendUnavailable
from ..utils.two_factor import consume_totp

# Bound to the user id (not a boolean) so a marker left in a shared browser
# session can never authorize a different account.
TWO_FACTOR_SESSION_KEY = 'session_2fa_verified_user_id'
CHALLENGE_URL_NAME = 'session_2fa_challenge'

# Session-authenticated surfaces in scope of the gate.
PROTECTED_PREFIXES = ('/admin/', '/api/admin/web/')
# The gate must not block its own escape hatches.
EXEMPT_PREFIXES = ('/admin/login/', '/admin/logout/')


def is_session_verified(request, user):
    """Whether this session already passed the 2FA challenge for ``user``."""
    return request.session.get(TWO_FACTOR_SESSION_KEY) == str(user.pk)


def requires_session_challenge(path):
    if not path.startswith(PROTECTED_PREFIXES):
        return False
    return not path.startswith(EXEMPT_PREFIXES)


def challenge_url(request):
    return f'{reverse(CHALLENGE_URL_NAME)}?{urlencode({"next": request.get_full_path()})}'


class TwoFactorSessionMiddleware:
    """Redirect session-authenticated 2FA users to the challenge page."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if (
            user is not None
            and user.is_authenticated
            and getattr(user, 'two_factor_enabled', False)
            and requires_session_challenge(request.path_info)
            and not is_session_verified(request, user)
        ):
            return redirect(challenge_url(request))
        return self.get_response(request)


class TwoFactorChallengeForm(forms.Form):
    code = forms.CharField(
        label='Authentication code',
        max_length=16,
        widget=forms.TextInput(
            attrs={'autocomplete': 'one-time-code', 'autofocus': True}
        ),
    )
    next = forms.CharField(required=False, widget=forms.HiddenInput)


def _safe_next(request, value):
    """Only follow local redirects; anything else falls back to the admin."""
    if value and url_has_allowed_host_and_scheme(
        value,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return value
    return reverse('admin:index')


def challenge(request):
    """Ask for a TOTP or backup code before the session may use admin pages."""
    user = request.user
    if not user.is_authenticated:
        return redirect(
            f'{reverse("admin:login")}?{urlencode({"next": request.get_full_path()})}'
        )

    next_url = request.POST.get('next') or request.GET.get('next') or ''
    if not user.two_factor_enabled:
        return redirect(_safe_next(request, next_url))

    if request.method == 'POST':
        form = TwoFactorChallengeForm(request.POST)
        if form.is_valid():
            code = form.cleaned_data['code'].strip()
            key = user_lockout_key(request, user.pk)
            try:
                locked = is_locked_out(key)
                # consume_totp enforces the replay guard; a backup code is
                # single use inside verify_backup_code.
                valid = not locked and (
                    (
                        code.isdigit()
                        and len(code) == 6
                        and consume_totp(user, code)
                    )
                    or user.verify_backup_code(code)
                )
                if valid:
                    clear_failures(key)
                elif not locked:
                    record_failure(key)
            except AuthBackendUnavailable:
                # Same contract as the JWT challenge: fail closed with a 503.
                return HttpResponse(
                    'Authentication is temporarily unavailable. Try again later.',
                    status=503,
                )
            if valid:
                request.session[TWO_FACTOR_SESSION_KEY] = str(user.pk)
                return redirect(_safe_next(request, next_url))
            if locked:
                form.add_error(None, 'Too many failed attempts. Try again later.')
            else:
                form.add_error('code', 'Invalid authentication code.')
    else:
        form = TwoFactorChallengeForm(initial={'next': next_url})
    return render(request, 'users/session_2fa_challenge.html', {'form': form})
