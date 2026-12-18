import secrets

from django.conf import settings
from django.core.mail import send_mail
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from ..models import CustomUser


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
