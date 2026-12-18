import pyotp
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from ..serializers import (
    BackupCodesSerializer,
    TwoFactorChallengeSerializer,
    TwoFactorDisableSerializer,
    TwoFactorStatusSerializer,
    TwoFactorVerifySerializer,
    ValidateBackupCodeSerializer,
)
from ..throttles import (
    TwoFactorChallengeThrottle,
    TwoFactorManageThrottle,
)
from ..utils.credentials import clear_password_reset_state
from ..utils.lockout import (
    clear_failures,
    is_locked_out,
    record_failure,
    user_lockout_key,
)
from ..utils.sessions import (
    revoke_user_tokens,
)
from ..utils.two_factor import (
    consume_challenge_token,
    consume_totp,
    generate_totp_secret,
    get_challenge_user,
)
from .auth import _auth_payload, _issue_tokens, _record_session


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
