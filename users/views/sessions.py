
from django.contrib.auth import logout
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
)
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from ..models import UserSession
from ..utils.sessions import (
    blacklist_jti,
    blacklist_user_tokens,
    revoke_access_token,
    revoke_session_access,
)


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
