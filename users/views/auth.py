import json

from rest_framework import status
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from ..models import Student, UserSession
from ..serializers import (
    CustomUserSerializer,
    SignInSerializer,
    SignUpSerializer,
    StudentProfileSerializer,
)
from ..throttles import (
    SignInThrottle,
    SignUpThrottle,
)
from ..utils.lockout import (
    account_lockout_key,
    clear_failures,
    client_ip,
    is_locked_out,
    record_failure,
)
from ..utils.two_factor import (
    create_challenge_token,
    requires_2fa,
)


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
