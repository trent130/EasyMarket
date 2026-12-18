from django.contrib.auth.models import update_last_login
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed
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

from ..models import CustomUser, UserSession
from ..throttles import (
    TokenObtainThrottle,
    TokenRefreshThrottle,
)
from ..utils.lockout import (
    account_lockout_key,
    clear_failures,
    is_locked_out,
    record_failure,
)
from ..utils.sessions import (
    claim_refresh_jti,
)
from ..utils.two_factor import (
    create_challenge_token,
    requires_2fa,
)
from .auth import _record_session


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
