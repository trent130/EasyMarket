import secrets

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from ..models import CustomUser
from ..throttles import (
    PasswordResetThrottle,
)
from ..utils.credentials import clear_password_reset_state
from ..utils.sessions import (
    revoke_user_tokens,
)
from .auth import _auth_payload, _issue_tokens, _record_session

RATE_LIMIT_WINDOW = 60 * 60
RATE_LIMIT_MAX_REQUESTS = 5
RATE_LIMIT_PREFIX = "password_reset_rate_limit:"


def rate_limit(identifier):
    """Cache-based fixed-window rate limit. False when the limit is exceeded."""
    key = f"{RATE_LIMIT_PREFIX}{(identifier or '').strip().lower()}"
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, RATE_LIMIT_WINDOW)
        count = 1
    return count <= RATE_LIMIT_MAX_REQUESTS


def send_password_reset_email(email, reset_token):
    subject = "Password Reset Request"
    frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000')
    reset_link = f"{frontend_url}/reset-password?token={reset_token}"

    try:
        html_message = render_to_string('emails/password_reset_email.html', {
            'reset_link': reset_link,
            'email': email
        })
        plain_message = f"Click the link to reset your password: {reset_link}"
    except Exception:
        html_message = None
        plain_message = f"Click the link to reset your password: {reset_link}"

    try:
        send_mail(
            subject,
            plain_message,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            html_message=html_message,
            fail_silently=False,
        )
    except Exception:
        pass


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([PasswordResetThrottle])
def forgot_password(request):
    """Handle forgot password"""
    email = request.data.get('email')

    if not email:
        return Response({'error': 'Email is required'}, status=status.HTTP_400_BAD_REQUEST)

    if not rate_limit(email):
        return Response({'error': 'Too many requests. Please try again later.'},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)

    reset_token = secrets.token_urlsafe(32)
    reset_token_expiry = timezone.now() + timezone.timedelta(hours=1)

    try:
        user = CustomUser.objects.get(email=email)
        user.reset_token = reset_token
        user.reset_token_expiry = reset_token_expiry
        user.save(update_fields=['reset_token', 'reset_token_expiry'])
        send_password_reset_email(email, reset_token)
    except CustomUser.DoesNotExist:
        pass

    return Response({'message': 'If an account exists for this email, a password reset link has been sent.'})


@api_view(['PUT', 'POST'])
@permission_classes([AllowAny])
@throttle_classes([PasswordResetThrottle])
def reset_password(request):
    """Reset password using the reset token."""
    token = request.data.get('token')
    new_password = request.data.get('new_password')
    confirm_password = (
        request.data.get('confirm_password')
        or request.data.get('new_password_confirm')
    )

    if not token or not new_password:
        return Response({'error': 'Token and new password are required'}, status=status.HTTP_400_BAD_REQUEST)

    if not confirm_password or new_password != confirm_password:
        return Response({'error': 'Password confirmation does not match'}, status=status.HTTP_400_BAD_REQUEST)

    # Unknown, expired and invalidated tokens all take this single path: a
    # token invalidated by a credential change is cleared from the row, so it
    # cannot be told apart from one that was never issued.
    with transaction.atomic():
        # Lock the row so a concurrent password/2FA change cannot invalidate
        # the token between this lookup and the save below.
        user = CustomUser.objects.select_for_update().filter(
            reset_token=token,
            reset_token_expiry__gt=timezone.now(),
        ).first()
        if user is None:
            return Response({'error': 'Invalid or expired reset token'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(new_password, user=user)
        except DjangoValidationError as exc:
            return Response({'error': exc.messages}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save(update_fields=clear_password_reset_state(user, ['password']))
    # Every JWT issued before the reset is revoked: refresh tokens are
    # blacklisted and token_version invalidates outstanding access tokens.
    revoke_user_tokens(user)

    return Response({'message': 'Password has been reset successfully'})


@api_view(['PATCH', 'POST'])
@permission_classes([IsAuthenticated])
def change_password(request):
    """Change password for an authenticated user and revoke other sessions."""
    current_password = request.data.get('current_password')
    new_password = request.data.get('new_password')
    confirm_password = (
        request.data.get('confirm_password')
        or request.data.get('new_password_confirm')
    )

    if not current_password or not new_password:
        return Response(
            {'error': 'current_password and new_password are required'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not confirm_password or new_password != confirm_password:
        return Response(
            {'error': 'Password confirmation does not match'},
            status=status.HTTP_400_BAD_REQUEST
        )

    user = request.user
    if not user.check_password(current_password):
        return Response(
            {'error': 'Current password is incorrect'},
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        validate_password(new_password, user=user)
    except DjangoValidationError as exc:
        return Response({'error': exc.messages}, status=status.HTTP_400_BAD_REQUEST)

    was_verified = bool(request.auth) and request.auth.get('2fa') is True
    user.set_password(new_password)
    # Any reset token issued before this change must die with the old
    # password, in the same UPDATE that writes the new one.
    user.save(update_fields=clear_password_reset_state(user, ['password']))

    # Revoke every session, bumping token_version so outstanding access tokens
    # die immediately, then hand the caller a fresh pair.
    revoke_user_tokens(user)
    refresh = _issue_tokens(user, two_factor_verified=was_verified)
    _record_session(request, user, refresh)

    return Response({'message': 'Password changed successfully', **_auth_payload(user, refresh)})
