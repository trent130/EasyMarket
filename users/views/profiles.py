
from django.contrib.auth.hashers import check_password as check_hash
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
)
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..models import CustomUser, Student, UserPreferences, UserProfile
from ..permissions import TwoFactorVerified
from ..serializers import (
    AvatarUploadSerializer,
    CurrentUserSerializer,
    CurrentUserUpdateSerializer,
    StudentProfileSerializer,
    UserPreferencesUpdateSerializer,
    UserProfileSerializer,
    save_avatar,
)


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
