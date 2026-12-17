import json
import secrets

import pyotp
from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.hashers import check_password as check_hash
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import update_last_login
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenObtainSerializer,
    TokenRefreshSerializer,
)
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .models import CustomUser, Student, UserPreferences, UserProfile, UserSession
from .permissions import TwoFactorVerified
from .serializers import (
    AvatarUploadSerializer,
    BackupCodesSerializer,
    CurrentUserSerializer,
    CurrentUserUpdateSerializer,
    CustomUserSerializer,
    SignInSerializer,
    SignUpSerializer,
    StudentProfileSerializer,
    TwoFactorChallengeSerializer,
    TwoFactorDisableSerializer,
    TwoFactorStatusSerializer,
    TwoFactorVerifySerializer,
    UserPreferencesUpdateSerializer,
    UserProfileSerializer,
    ValidateBackupCodeSerializer,
    save_avatar,
)
from .throttles import (
    PasswordResetThrottle,
    SignInThrottle,
    SignUpThrottle,
    TokenObtainThrottle,
    TokenRefreshThrottle,
    TwoFactorChallengeThrottle,
    TwoFactorManageThrottle,
)
from .utils.credentials import clear_password_reset_state
from .utils.lockout import (
    account_lockout_key,
    clear_failures,
    client_ip,
    is_locked_out,
    record_failure,
    user_lockout_key,
)
from .utils.sessions import (
    blacklist_jti,
    blacklist_user_tokens,
    claim_refresh_jti,
    revoke_access_token,
    revoke_session_access,
    revoke_user_tokens,
)
from .utils.two_factor import (
    consume_challenge_token,
    consume_totp,
    create_challenge_token,
    generate_totp_secret,
    get_challenge_user,
    requires_2fa,
)

RATE_LIMIT_WINDOW = 60 * 60
RATE_LIMIT_MAX_REQUESTS = 5
RATE_LIMIT_PREFIX = "password_reset_rate_limit:"


# Create your views here.
@receiver(post_save, sender=CustomUser)
def create_user_profile(sender, instance, created, **kwargs):
    if created and not instance.is_superuser:  # Prevent duplicate profiles for superusers
        UserProfile.objects.get_or_create(user=instance)  # Ensures no duplicate profiles


class UserProfileViewSet(viewsets.ModelViewSet):
    """
    API endpoint for managing user profiles.
    Supports retrieving and updating user profile information.
    """
    queryset = UserProfile.objects.all()
    serializer_class = UserProfileSerializer
    permission_classes = [permissions.IsAuthenticated, TwoFactorVerified]  # Only authenticated users can access this
    parser_classes = (MultiPartParser, FormParser)  # Allow file uploads

    def get_queryset(self):
        """
        Restricts the returned profiles to the logged-in user.
        """
        return UserProfile.objects.filter(user=self.request.user)

    def perform_update(self, serializer):
        """
        Ensures that the user can only update their own profile.
        """
        serializer.save(user=self.request.user)

    def retrieve(self, request, *args, **kwargs):
        """
        Retrieve the authenticated user's profile.
        """
        instance = self.get_queryset().first()  # Get the current user's profile
        serializer = self.get_serializer(instance)
        return Response(serializer.data)


def _request_ip(request):
    ip = client_ip(request)
    return None if ip == 'unknown' else ip


def _issue_tokens(user, two_factor_verified=False):
    """Create a refresh token carrying revocation and per-login 2FA claims."""
    refresh = RefreshToken.for_user(user)
    refresh['token_version'] = user.token_version
    refresh['2fa'] = bool(two_factor_verified)
    return refresh


def _auth_payload(user, refresh):
    return {
        'refresh': str(refresh),
        'access': str(refresh.access_token),
        'user_id': str(user.id),
        'email': user.email,
        'username': user.username,
    }


def _record_session(request, user, refresh):
    """Track the login and tag its tokens with the session id (``sid``).

    Access tokens copy the refresh token's claims, so every access token
    derived from this session - now or after rotation - carries its ``sid``
    and is rejected once the session is terminated.
    """
    try:
        session = UserSession.objects.create(
            user=user,
            jti=refresh['jti'],
            ip_address=_request_ip(request),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:512],
        )
    except Exception:
        return
    refresh['sid'] = str(session.pk)


def _current_refresh_jti(request):
    raw_token = request.META.get('HTTP_X_REFRESH_TOKEN')
    if not raw_token:
        return None
    try:
        return RefreshToken(raw_token)['jti']
    except Exception:
        return None


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([TwoFactorManageThrottle])
def enable_2fa(request):
    """Start 2FA setup: return a secret/QR without enabling 2FA yet."""
    user = request.user

    if user.two_factor_enabled:
        return Response({'error': 'Two-factor authentication is already enabled'}, status=status.HTTP_400_BAD_REQUEST)

    secret = generate_totp_secret()
    user.set_totp_secret(secret)
    user.two_factor_enabled = False
    user.two_factor_created_at = timezone.now()
    user.save(update_fields=['two_factor_secret', 'two_factor_enabled', 'two_factor_created_at'])

    totp = pyotp.TOTP(secret)
    provisioning_uri = totp.provisioning_uri(request.user.email, issuer_name="EasyMarket")

    return Response({'secret': secret, 'qr_code_url': provisioning_uri})


@api_view(['POST'])
@permission_classes([AllowAny])
@parser_classes([JSONParser])  # Add JSONParser to handle JSON data properly
@throttle_classes([SignInThrottle])
def signin(request):
    """Handle user signin, gating token issuance on 2FA when enabled."""
    data = request.data
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return Response({'error': 'Invalid JSON data'}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(data, dict):
        return Response({'error': 'Invalid JSON data'}, status=status.HTTP_400_BAD_REQUEST)

    key = account_lockout_key(request, data.get('username_or_email', ''))
    if is_locked_out(key):
        return Response(
            {'error': 'Too many failed attempts. Try again later.'},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    serializer = SignInSerializer(data=data, context={'request': request})
    if not serializer.is_valid():
        record_failure(key)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    user = serializer.validated_data['user']

    if requires_2fa(user):
        # Do not clear the shared lockout bucket here: the password is only
        # half of the authentication, and clearing would reset the 2FA
        # challenge budget on every password success. The challenge endpoint
        # clears it once the second factor is verified.
        return Response(
            {'requires_2fa': True, 'challenge_token': create_challenge_token(user)},
            status=status.HTTP_200_OK,
        )

    clear_failures(key)

    refresh = _issue_tokens(user)
    _record_session(request, user, refresh)
    return Response(_auth_payload(user, refresh), status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([SignUpThrottle])
def signup(request):
    """Sign up a user with improved validation and response"""
    serializer = SignUpSerializer(data=request.data)
    
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        user = serializer.save()
        
        # Prepare response data
        response_data = {
            'message': 'User created successfully',
            'user': CustomUserSerializer(user).data
        }
        
        # Add student profile if user is a student
        try:
            student_profile = Student.objects.get(user=user)
            response_data['student_profile'] = StudentProfileSerializer(student_profile).data
        except Student.DoesNotExist:
            pass
        
        return Response(response_data, status=status.HTTP_201_CREATED)
        
    except Exception:
        return Response({'error': 'Failed to create user'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated, TwoFactorVerified])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def get_current_user(request):
    """Get or partially update current user profile fields."""
    if request.method == 'PATCH':
        update = CurrentUserUpdateSerializer(
            data=request.data, partial=True, context={'request': request}
        )
        if not update.is_valid():
            return Response(update.errors, status=status.HTTP_400_BAD_REQUEST)
        if update.validated_data:
            editable_fields = list(update.validated_data)
            with transaction.atomic():
                # Re-read the row under a lock: request.user was loaded when
                # the JWT was authenticated and may already be stale. Writing
                # only the validated columns keeps concurrent credential
                # changes (password, token_version, 2FA state, flags) intact.
                user = CustomUser.objects.select_for_update().get(pk=request.user.pk)
                for field in editable_fields:
                    setattr(user, field, update.validated_data[field])
                user.save(update_fields=editable_fields)
            request.user.refresh_from_db()
        if 'avatar' in request.FILES:
            avatar_serializer = AvatarUploadSerializer(data={'avatar': request.FILES['avatar']})
            avatar_serializer.is_valid(raise_exception=True)
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            save_avatar(profile, avatar_serializer.validated_data['avatar'])
            request.user.refresh_from_db()

    serializer = CurrentUserSerializer(request.user, context={'request': request})
    return Response(serializer.data, status=status.HTTP_200_OK)


def _coerce_boolean(value):
    """Return a bool for accepted payload values, or None when invalid."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return value.lower() in ('true', '1', 'yes')
    return None


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated, TwoFactorVerified])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def user_settings(request):
    """Get or update user notification preferences and avatar."""
    prefs, _ = UserPreferences.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        try:
            profile = request.user.userprofile
            avatar_url = request.build_absolute_uri(profile.avatar.url) if profile.avatar else None
        except UserProfile.DoesNotExist:
            avatar_url = None

        return Response({
            'username': request.user.username,
            'email': request.user.email,
            'email_notifications': prefs.email_notifications,
            'push_notifications': prefs.push_notifications,
            'dark_mode': prefs.dark_mode,
            'language': prefs.language,
            'currency': prefs.currency,
            'timezone': prefs.timezone,
            'avatar': avatar_url,
        })

    # PATCH
    prefs_update = UserPreferencesUpdateSerializer(data=request.data, partial=True)
    if not prefs_update.is_valid():
        return Response(prefs_update.errors, status=status.HTTP_400_BAD_REQUEST)

    bool_fields = {'email_notifications', 'push_notifications', 'dark_mode'}
    bool_values = {}
    bool_errors = {}
    for field in bool_fields:
        if field in request.data:
            value = _coerce_boolean(request.data[field])
            if value is None:
                bool_errors[field] = ['Must be a boolean.']
            else:
                bool_values[field] = value
    if bool_errors:
        return Response(bool_errors, status=status.HTTP_400_BAD_REQUEST)

    if 'avatar' in request.FILES:
        avatar_serializer = AvatarUploadSerializer(data={'avatar': request.FILES['avatar']})
        avatar_serializer.is_valid(raise_exception=True)
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        save_avatar(profile, avatar_serializer.validated_data['avatar'])
        request.user.refresh_from_db()

    for field, value in bool_values.items():
        setattr(prefs, field, value)

    for field, value in prefs_update.validated_data.items():
        setattr(prefs, field, value)
    prefs.save()

    try:
        profile = request.user.userprofile
        avatar_url = request.build_absolute_uri(profile.avatar.url) if profile.avatar else None
    except UserProfile.DoesNotExist:
        avatar_url = None

    return Response({
        'username': request.user.username,
        'email': request.user.email,
        'email_notifications': prefs.email_notifications,
        'push_notifications': prefs.push_notifications,
        'dark_mode': prefs.dark_mode,
        'language': prefs.language,
        'currency': prefs.currency,
        'timezone': prefs.timezone,
        'avatar': avatar_url,
    })


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated, TwoFactorVerified])
def update_student_profile(request):
    """Update student profile information"""
    try:
        student = Student.objects.get(user=request.user)
    except Student.DoesNotExist:
        return Response({'error': 'Student profile not found'}, status=status.HTTP_404_NOT_FOUND)
    
    serializer = StudentProfileSerializer(student, data=request.data, partial=True)
    
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)
    
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([TwoFactorManageThrottle])
def verify_2fa(request):
    """Verify a TOTP code against the server-stored secret.

    Used both to finish 2FA setup (enabling only after the user proves
    possession of the authenticator) and to re-check an enabled account.
    """
    user = request.user
    serializer = TwoFactorVerifySerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    if not user.get_totp_secret():
        return Response({'error': '2FA setup has not been started'}, status=status.HTTP_400_BAD_REQUEST)

    if not consume_totp(user, serializer.validated_data['token']):
        return Response({'error': 'Invalid token'}, status=status.HTTP_400_BAD_REQUEST)

    if not user.two_factor_enabled:
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_enabled'])
        backup_codes = user.generate_backup_codes()
        # Enrolment revokes every session issued before 2FA existed (refresh
        # tokens blacklisted, token_version bumped). The replacement pair is
        # minted after the bump, so it carries the new token_version and is
        # the only pair that stays valid.
        revoke_user_tokens(user)
        refresh = _issue_tokens(user, two_factor_verified=True)
        _record_session(request, user, refresh)
        return Response({
            'success': True,
            'backup_codes': backup_codes,
            **_auth_payload(user, refresh),
        })

    return Response({'success': True})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_2fa_status(request):
    """Get 2FA status for a user"""
    serializer = TwoFactorStatusSerializer(request.user)
    return Response(serializer.data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([TwoFactorManageThrottle])
def disable_2fa(request):
    """Disable 2FA for a user"""
    user = request.user

    if not user.two_factor_enabled:
        return Response({'error': 'Two-factor authentication is not enabled'}, status=status.HTTP_400_BAD_REQUEST)

    serializer = TwoFactorDisableSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    if not consume_totp(user, serializer.validated_data['token']):
        return Response({'error': 'Invalid token'}, status=status.HTTP_400_BAD_REQUEST)

    user.two_factor_enabled = False
    user.two_factor_secret = None
    user.backup_codes = []
    user.two_factor_created_at = None
    user.two_factor_last_used_at = None
    update_fields = [
        'two_factor_enabled', 'two_factor_secret', 'backup_codes',
        'two_factor_created_at', 'two_factor_last_used_at',
    ]
    user.save(update_fields=clear_password_reset_state(user, update_fields))

    # Old tokens can still carry a 2fa=True claim; revoke them so re-enabling
    # 2FA later cannot resurrect them, then hand the caller a fresh pair.
    revoke_user_tokens(request.user)
    refresh = _issue_tokens(request.user)
    _record_session(request, request.user, refresh)
    return Response({
        'message': 'Two-factor authentication has been disabled',
        **_auth_payload(request.user, refresh),
    })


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

@api_view(['POST'])
@permission_classes([AllowAny])
def verify_email(request):
    """Verify email address using a token"""
    token = request.data.get('token')
    if not token:
        return Response({'error': 'Token is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        user = CustomUser.objects.get(email_verification_token=token)
    except CustomUser.DoesNotExist:
        return Response({'error': 'Invalid or expired token'}, status=status.HTTP_400_BAD_REQUEST)

    user.email_verified = True
    user.email_verification_token = ''
    user.save(update_fields=['email_verified', 'email_verification_token'])
    return Response({'message': 'Email verified successfully'})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def resend_verification(request):
    """Resend verification email to the authenticated user"""
    user = request.user
    if user.email_verified:
        return Response({'message': 'Email already verified'})

    token = secrets.token_urlsafe(32)
    user.email_verification_token = token
    user.save(update_fields=['email_verification_token'])

    try:
        send_mail(
            'Verify your email',
            f'Your verification token: {token}',
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=True,
        )
    except Exception:
        pass

    return Response({'message': 'Verification email sent'})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def security_questions(request):
    """Get or save security questions for the authenticated user."""
    prefs, _ = UserPreferences.objects.get_or_create(user=request.user)
    if request.method == 'GET':
        questions_out = [
            {'id': str(i), 'question': q['question']}
            for i, q in enumerate(prefs.security_questions)
        ]
        return Response({
            'has_security_questions': bool(prefs.security_questions),
            'questions': questions_out,
        })

    raw = request.data.get('securityQuestions', [])
    stored = []
    for item in raw:
        q = item.get('question', '').strip()
        a = item.get('answer', '').strip().lower()
        if q and a:
            stored.append({'question': q, 'answer_hash': make_password(a)})
    prefs.security_questions = stored
    prefs.save()
    return Response({'message': 'Security questions saved', 'count': len(stored)})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def verify_security_questions(request):
    """Verify answers to the authenticated user's security questions."""
    answers = request.data.get('answers', [])
    if not answers:
        return Response({'error': 'Answers are required'}, status=status.HTTP_400_BAD_REQUEST)

    prefs, _ = UserPreferences.objects.get_or_create(user=request.user)
    stored = prefs.security_questions
    if not stored:
        return Response({'error': 'No security questions set'}, status=status.HTTP_400_BAD_REQUEST)

    verified = len(answers) >= len(stored) and all(
        check_hash(str(ans.get('answer', '')).strip().lower(), q['answer_hash'])
        for ans, q in zip(answers, stored)
    )
    return Response({'verified': verified})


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

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def validate_backup_code(request):
    """Validate a backup code for 2FA recovery.

    Backup codes can complete a login challenge, so only a token that already
    passed a 2FA challenge may consume one. An unverified access token (stolen
    before the challenge) must not be able to burn the account's codes.
    """
    auth = getattr(request, 'auth', None)
    if not (auth and auth.get('2fa') is True):
        return Response(
            {'error': 'Two-factor authentication required', 'code': '2FA_REQUIRED'},
            status=status.HTTP_403_FORBIDDEN,
        )
    user = request.user
    if not user.two_factor_enabled:
        return Response({'error': '2FA is not enabled'}, status=status.HTTP_400_BAD_REQUEST)

    serializer = ValidateBackupCodeSerializer(data=request.data)
    if serializer.is_valid():
        if user.verify_backup_code(serializer.validated_data['code']):
            return Response({'success': True})
        return Response({'error': 'Invalid backup code'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def signout(request):
    """Logout a user, terminating the login session the request belongs to."""
    # Targeted session revocation: this access token's jti and every sibling
    # access token of the same login session (``sid``) are rejected until they
    # expire, so the user's other sessions stay valid. Fails closed (503) when
    # the security cache is unavailable.
    sid = request.auth.get('sid') if request.auth else None
    revoke_access_token(request.auth)
    revoke_session_access(sid)
    refresh_token = (
        request.data.get('refresh')
        or request.META.get('HTTP_X_REFRESH_TOKEN')
    )
    if refresh_token:
        try:
            token = RefreshToken(refresh_token)
            jti = token['jti']
            # Only the caller's own refresh token, and only one of the session
            # being logged out, may be blacklisted by this request.
            token_sid = token.get('sid')
            if str(token.get('user_id')) == str(request.user.pk) and not (
                sid and token_sid and str(token_sid) != str(sid)
            ):
                token.blacklist()
                UserSession.objects.filter(jti=jti).update(is_active=False)
        except Exception:
            pass
    if sid:
        session = UserSession.objects.filter(pk=sid, user=request.user).first()
        if session is not None:
            blacklist_jti(session.jti)
            session.is_active = False
            session.save(update_fields=['is_active'])
    logout(request)
    return Response({'message': 'Logout successful'}, status=status.HTTP_200_OK)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def list_sessions(request):
    """List active sessions (GET) or terminate all other sessions (DELETE)."""
    current_jti = _current_refresh_jti(request)

    if request.method == 'GET':
        sessions = UserSession.objects.filter(user=request.user, is_active=True)
        data = [
            {
                'id': str(s.id),
                'ip_address': s.ip_address or 'Unknown',
                'device': s.user_agent or 'Unknown device',
                'last_active': s.last_active.isoformat(),
                'created_at': s.created_at.isoformat(),
                'is_current': current_jti is not None and s.jti == current_jti,
            }
            for s in sessions
        ]
        return Response(data)

    # DELETE - terminate all other active sessions. Without the header we
    # cannot tell which session is the caller's, so never blacklist blindly.
    if not current_jti:
        return Response(
            {'error': 'X-Refresh-Token header is required to identify the current session'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    others = UserSession.objects.filter(user=request.user, is_active=True).exclude(jti=current_jti)
    for session in others:
        revoke_session_access(session.pk)
        blacklist_jti(session.jti)
    others.update(is_active=False)
    # Also revoke refresh tokens that were never tracked as a session; unlike
    # revoke_user_tokens this never bumps token_version, so the caller stays
    # signed in.
    blacklist_user_tokens(request.user, exclude_jti=current_jti)
    return Response({'message': 'All other sessions terminated'})


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def terminate_session(request, session_id):
    """Terminate a specific session by ID."""
    session = get_object_or_404(UserSession, id=session_id, user=request.user)
    current_jti = _current_refresh_jti(request)
    current_sid = request.auth.get('sid') if request.auth else None
    if (current_jti and session.jti == current_jti) or (
        current_sid and str(session.pk) == current_sid
    ):
        return Response(
            {'error': 'Cannot terminate the current session; use logout'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    revoke_session_access(session.pk)
    blacklist_jti(session.jti)
    session.is_active = False
    session.save(update_fields=['is_active'])
    return Response({'message': 'Session terminated'})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([TwoFactorManageThrottle])
def regenerate_backup_codes(request):
    """Regenerate backup codes for 2FA"""
    user = request.user
    if not user.two_factor_enabled:
        return Response(
            {'error': '2FA is not enabled'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Backup codes can complete a login challenge, so they may only be
    # regenerated from a completed 2FA challenge or after a fresh proof.
    auth = getattr(request, 'auth', None)
    if not (auth and auth.get('2fa') is True):
        proof = request.data.get('token') or request.data.get('code')
        if not proof:
            return Response(
                {'error': 'Two-factor proof required'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not (consume_totp(user, proof) or user.verify_backup_code(proof)):
            return Response(
                {'error': 'Invalid two-factor proof'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    backup_codes = user.generate_backup_codes()
    serializer = BackupCodesSerializer(data={'codes': backup_codes})
    if serializer.is_valid():
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    def get_token(self, user):
        token = super().get_token(user)
        token['token_version'] = user.token_version
        token['2fa'] = False
        return token

    def validate(self, attrs):
        # Authenticate first, mint tokens only when 2FA is satisfied.
        data = TokenObtainSerializer.validate(self, attrs)
        if requires_2fa(self.user):
            return {
                'requires_2fa': True,
                'challenge_token': create_challenge_token(self.user),
            }
        refresh = self.get_token(self.user)
        # Surfaced so the view can record the session for this token pair
        # before it is serialized: both tokens must carry the session's sid.
        self.refresh = refresh
        if jwt_settings.UPDATE_LAST_LOGIN:
            update_last_login(None, self.user)
        data['user_id'] = str(self.user.id)
        data['email'] = self.user.email
        data['username'] = self.user.username
        return data


class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer
    throttle_classes = [TokenObtainThrottle]

    def post(self, request, *args, **kwargs):
        # Key on the field the serializer authenticates (USERNAME_FIELD), not
        # on any extra untrusted field: a caller can rotate `username` while
        # the password being checked belongs to the email account.
        if not isinstance(request.data, dict):
            return Response(
                {'error': 'Invalid JSON data'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        key = account_lockout_key(
            request,
            request.data.get(CustomUser.USERNAME_FIELD, ''),
        )
        if is_locked_out(key):
            return Response(
                {'error': 'Too many failed attempts. Try again later.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except Exception:
            record_failure(key)
            return Response(
                {'error': 'Invalid credentials'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if not serializer.validated_data.get('requires_2fa'):
            # Password-only success must not reset the 2FA challenge budget;
            # the challenge endpoint clears the shared bucket after 2FA.
            clear_failures(key)
            # The primary SPA login path must track its session like signin
            # does, or "terminate all other sessions" cannot revoke it.
            _record_session(request, serializer.user, serializer.refresh)
            # Serialize only now, after the session exists, so both tokens
            # carry its sid and are rejected once it is terminated.
            serializer.validated_data['refresh'] = str(serializer.refresh)
            serializer.validated_data['access'] = str(serializer.refresh.access_token)
        return Response(serializer.validated_data)


class CustomTokenRefreshSerializer(TokenRefreshSerializer):
    """Keep the tracked UserSession row in sync when refresh tokens rotate."""

    def validate(self, attrs):
        old_jti = None
        try:
            old_token = RefreshToken(attrs['refresh'])
            old_jti = old_token['jti']
            user_id = old_token.get('user_id')
            claimed_version = old_token.get('token_version', 0)
        except Exception:
            user_id = None
            claimed_version = None
        if user_id is not None and claimed_version is not None:
            user = CustomUser.objects.filter(pk=user_id).first()
            if user is not None and claimed_version != user.token_version:
                raise AuthenticationFailed('Token has been revoked', code='token_revoked')
        if old_jti:
            session = UserSession.objects.filter(jti=old_jti).first()
            if session is not None and not session.is_active:
                raise AuthenticationFailed(
                    'Session has been terminated', code='session_terminated'
                )
            # Single-use redemption: only the request that wins this atomic
            # claim may rotate the token. Without it the blacklist check
            # inside super().validate() and the blacklist write happen as two
            # separate statements, so concurrent exchanges of one refresh
            # token all pass the check and each returns a new token pair. A
            # request that loses the race is refused exactly like a token
            # that is already blacklisted.
            if not claim_refresh_jti(old_jti, old_token['exp']):
                raise TokenError('Token is blacklisted')
        data = super().validate(attrs)
        new_refresh = data.get('refresh')
        if old_jti and new_refresh:
            try:
                new_jti = RefreshToken(new_refresh)['jti']
            except Exception:
                new_jti = None
            if new_jti:
                UserSession.objects.filter(jti=old_jti).update(
                    jti=new_jti, last_active=timezone.now()
                )
        return data


class CustomTokenRefreshView(TokenRefreshView):
    serializer_class = CustomTokenRefreshSerializer
    throttle_classes = [TokenRefreshThrottle]


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([TwoFactorChallengeThrottle])
def two_factor_challenge(request):
    """Exchange a 2FA login challenge for JWTs using TOTP or a backup code."""
    serializer = TwoFactorChallengeSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    user, jti = get_challenge_user(serializer.validated_data['challenge_token'])
    if user is None:
        return Response({'error': 'Invalid or expired challenge'}, status=status.HTTP_401_UNAUTHORIZED)

    key = user_lockout_key(request, user.pk)
    if is_locked_out(key):
        return Response(
            {'error': 'Too many failed attempts. Try again later.'},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    if not user.two_factor_enabled:
        return Response({'error': 'Two-factor authentication is not enabled'}, status=status.HTTP_400_BAD_REQUEST)

    code = serializer.validated_data['token']
    valid = code.isdigit() and len(code) == 6 and consume_totp(user, code)
    if not valid:
        valid = user.verify_backup_code(code)

    if not valid:
        record_failure(key)
        return Response({'error': 'Invalid two-factor token'}, status=status.HTTP_401_UNAUTHORIZED)

    # Claim the single-use challenge before resetting the shared budget: a
    # replayed or raced challenge must not clear accumulated failures.
    if not consume_challenge_token(jti):
        return Response({'error': 'Challenge already used'}, status=status.HTTP_401_UNAUTHORIZED)
    clear_failures(key)
    refresh = _issue_tokens(user, two_factor_verified=True)
    _record_session(request, user, refresh)
    return Response(_auth_payload(user, refresh), status=status.HTTP_200_OK)

# TODO: 1: implement the change password functionality, look at the user types and start aggregating them per 
# account type and permissions also
# TODO: 2: issues with the signup functionality, something to do with 'str' does not have a 'get' method.
