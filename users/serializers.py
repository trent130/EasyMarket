import io
import string
import uuid

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from rest_framework import serializers

from .models import Student, UserPreferences, UserProfile

CustomUser = get_user_model()

MAX_AVATAR_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_AVATAR_PIXELS = 25_000_000  # decompression-bomb guard before full decode
ALLOWED_AVATAR_FORMATS = {'JPEG', 'PNG', 'WEBP', 'GIF'}
AVATAR_MAX_DIMENSION = 1024
DEFAULT_AVATAR_NAME = 'avatars/default.jpg'
_AVATAR_EXTENSIONS = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp', 'GIF': '.gif'}


class AvatarImageField(serializers.ImageField):
    """Image field with a size cap and an allow-list of image formats."""
    default_error_messages = {
        'too_large': 'Avatar must be 5 MB or smaller.',
        'unsupported_format': 'Avatar must be a JPEG, PNG, WEBP or GIF image.',
    }

    def to_internal_value(self, data):
        if getattr(data, 'size', 0) > MAX_AVATAR_SIZE:
            self.fail('too_large')
        image = super().to_internal_value(data)
        image_format = getattr(getattr(image, 'image', None), 'format', None)
        if image_format and image_format.upper() not in ALLOWED_AVATAR_FORMATS:
            self.fail('unsupported_format')
        return image


class AvatarUploadSerializer(serializers.Serializer):
    avatar = AvatarImageField()


def process_avatar_upload(upload):
    """Re-encode an avatar with Pillow and give it a random, safe filename.

    Returns a ``ContentFile`` named ``<uuid>.jpg`` (or, if Pillow is not
    installed, ``<uuid>.<safe extension>`` without re-encoding).
    """
    upload.seek(0)
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:  # pragma: no cover - Pillow is a project dependency
        image_format = (getattr(getattr(upload, 'image', None), 'format', '') or '').upper()
        extension = _AVATAR_EXTENSIONS.get(image_format, '.bin')
        return ContentFile(upload.read(), name=f"{uuid.uuid4().hex}{extension}")

    try:
        image = Image.open(upload)
        if image.width * image.height > MAX_AVATAR_PIXELS:
            raise serializers.ValidationError(
                {'avatar': ['Avatar dimensions are too large.']}
            )
        image.load()
    except (UnidentifiedImageError, OSError):
        raise serializers.ValidationError({'avatar': ['Upload a valid image file.']})

    image_format = (image.format or '').upper()
    if image_format not in ALLOWED_AVATAR_FORMATS:
        raise serializers.ValidationError(
            {'avatar': ['Avatar must be a JPEG, PNG, WEBP or GIF image.']}
        )

    if image.mode != 'RGB':
        image = image.convert('RGB')
    image.thumbnail((AVATAR_MAX_DIMENSION, AVATAR_MAX_DIMENSION))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=85)
    return ContentFile(buffer.getvalue(), name=f"{uuid.uuid4().hex}.jpg")


def save_avatar(profile, upload):
    """Store a re-encoded avatar and delete the file it replaces."""
    old_name = profile.avatar.name if profile.avatar else None
    avatar = process_avatar_upload(upload)
    profile.avatar.save(avatar.name, avatar, save=True)
    if old_name and old_name != DEFAULT_AVATAR_NAME and old_name != profile.avatar.name:
        profile.avatar.storage.delete(old_name)
    return profile


class CustomUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, validators=[validate_password])
    full_name = serializers.ReadOnlyField()
    user_type_display = serializers.ReadOnlyField(source='get_user_type_display_name')

    class Meta:
        model = CustomUser
        fields = ['id', 'username', 'first_name', 'last_name', 'full_name', 'email', 'password', 'user_type', 'user_type_display', 'is_active', 'date_joined']
        read_only_fields = ['id', 'date_joined']

    def create(self, validated_data):  # pragma: no cover
        password = validated_data.pop('password')
        user = CustomUser(**validated_data)
        user.set_password(password)
        user.save()
        return user

    def validate_password(self, value):  # pragma: no cover
        try:
            validate_password(value)
        except DjangoValidationError as e:
            raise serializers.ValidationError(list(e.messages))
        return value


class StudentProfileSerializer(serializers.ModelSerializer):
    # User-related fields
    user_id = serializers.UUIDField(source='user.id', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    full_name = serializers.CharField(source='user.full_name', read_only=True)
    user_type = serializers.CharField(source='user.user_type', read_only=True)
    
    # Profile fields
    avatar = serializers.ImageField(source='user.userprofile.avatar', read_only=True)
    
    class Meta:
        model = Student
        fields = [
            'id', 'user_id', 'username', 'email', 'first_name', 'last_name', 'full_name',
            'user_type', 'bio', 'phone_number', 'date_of_birth', 'university', 'student_id',
            'avatar', 'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at',
        ]
    
    def update(self, instance, validated_data):
        # Handle user profile updates if needed
        return super().update(instance, validated_data)


class TwoFactorEnableSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()

    def validate(self, data):  # pragma: no cover
        """
        Validate that the user exists and 2FA is not enabled. If both
        conditions are met, return the data. If not, raise a
        serializers.ValidationError with a suitable message.
        """
        try:
            user = CustomUser.objects.get(pk=data['user_id'])
            if user.two_factor_enabled:
                raise serializers.ValidationError("2FA is already enabled")
            return data
        except CustomUser.DoesNotExist:
            raise serializers.ValidationError("User not found")


class TwoFactorVerifySerializer(serializers.Serializer):
    """Verify a TOTP code against the secret stored server-side."""

    token = serializers.CharField(max_length=6, min_length=6)

    def validate_token(self, value):
        """
        Validate that the token consists only of digits.

        Args:
            value (str): The token to be validated.

        Returns:
            str: The validated token if it contains only digits.

        Raises:
            serializers.ValidationError: If the token contains non-digit characters.
        """
        if not value.isdigit():
            raise serializers.ValidationError("Token must contain only digits")
        return value


class TwoFactorChallengeSerializer(serializers.Serializer):
    """Exchange a login challenge token plus TOTP/backup code for JWTs."""

    challenge_token = serializers.CharField()
    token = serializers.CharField(min_length=6, max_length=8)

    def validate_token(self, value):
        value = value.strip().upper()
        if not value.isalnum():
            raise serializers.ValidationError("Token must be alphanumeric")
        return value


class TwoFactorStatusSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomUser
        fields = ['two_factor_enabled']


class TwoFactorDisableSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=6, min_length=6)

    def validate_token(self, value):  # pragma: no cover
        """
        Validate that the token consists only of digits.

        Args:
            value (str): The token to be validated.

        Returns:
            str: The validated token if it contains only digits.

        Raises:
            serializers.ValidationError: If the token contains non-digit characters.
        """
        if not value.isdigit():
            raise serializers.ValidationError("Token must contain only digits")
        return value


class BackupCodesSerializer(serializers.Serializer):
    codes = serializers.ListField(
        child=serializers.CharField(max_length=8, min_length=8)
    )


class ValidateBackupCodeSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=8, min_length=8)

    def validate_code(self, value):
        """
        Validate that the code contains only uppercase letters and numbers.

        Args:
            value (str): The code to be validated.

        Returns:
            str: The validated code if it contains only valid characters.

        Raises:
            serializers.ValidationError: If the code contains invalid characters.
        """
        if not all(c in string.ascii_uppercase + string.digits for c in value):
            raise serializers.ValidationError(
                "Code must contain only uppercase letters and numbers"
            )
        return value


class SignInSerializer(serializers.Serializer):
    username_or_email = serializers.CharField(max_length=50)
    password = serializers.CharField(write_only=True)

    def validate(self, data):
        """
        Validate that the given username/email and password are valid.
        """
        username_or_email = data['username_or_email']
        password = data['password']

        # Use authenticate() which will utilize our custom backend
        user = authenticate(
            request=self.context.get('request'),
            username=username_or_email,
            password=password
        )

        if not user:
            raise serializers.ValidationError("Invalid credentials")

        data['user'] = user
        return data


class SignUpSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)

    class Meta:
        model = CustomUser
        fields = ['username', 'email', 'first_name', 'last_name', 'password', 'password_confirm', 'user_type']
        extra_kwargs = {
            'user_type': {'default': 'customer'}
        }

    def validate(self, data):
        if data['password'] != data['password_confirm']:
            raise serializers.ValidationError("Passwords don't match")
        return data

    def validate_user_type(self, value):
        if value == 'admin':
            raise serializers.ValidationError(
                'Admin accounts cannot be created through public signup'
            )
        return value

    def validate_password(self, value):  # pragma: no cover
        try:
            validate_password(value)
        except DjangoValidationError as e:
            raise serializers.ValidationError(list(e.messages))
        return value

    def validate_username(self, value):  # pragma: no cover
        if CustomUser.objects.filter(username=value).exists():
            raise serializers.ValidationError("Username already exists")
        return value

    def validate_email(self, value):  # pragma: no cover
        value = value.strip().lower()
        if CustomUser.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Email already exists")
        return value

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        password = validated_data.pop('password')
        user = CustomUser(**validated_data)
        user.set_password(password)
        user.save()
        return user


class UserProfileSerializer(serializers.ModelSerializer):
    user_info = serializers.SerializerMethodField()
    avatar = AvatarImageField(required=False)

    class Meta:
        model = UserProfile
        fields = ['id', 'user', 'avatar', 'user_info']
        extra_kwargs = {
            'user': {'read_only': True}
        }

    def get_user_info(self, obj):
        """Return user information"""
        return {
            'username': obj.user.username,
            'email': obj.user.email,
            'full_name': obj.user.full_name,
            'user_type': obj.user.user_type
        }

    def update(self, instance, validated_data):
        avatar = validated_data.pop('avatar', None)
        if avatar:
            save_avatar(instance, avatar)
        return super().update(instance, validated_data)


class AuthResponseSerializer(serializers.Serializer):
    """Serializer for authentication response"""
    access_token = serializers.CharField()
    refresh_token = serializers.CharField()
    user = CustomUserSerializer(read_only=True)
    student_profile = StudentProfileSerializer(read_only=True, required=False)


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):  # pragma: no cover
        """
        Validate that the given email address exists in the database.

        Args:
            value (str): The email address to be validated.

        Returns:
            str: The validated email address if it exists.

        Raises:
            serializers.ValidationError: If the email address does not exist.
        """
        if not CustomUser.objects.filter(email=value).exists():
            raise serializers.ValidationError("User with this email does not exist.")
        return value

class ChangePasswordSerializer(serializers.Serializer):
    def validate_user(self, value):  # pragma: no cover
        pass


class UserPreferencesSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserPreferences
        fields = ['email_notifications', 'push_notifications', 'dark_mode', 'language', 'currency', 'timezone']


class UserPreferencesUpdateSerializer(serializers.Serializer):
    """Bounded string fields accepted by PATCH /auth/settings/."""

    language = serializers.CharField(max_length=10, required=False, allow_blank=True)
    currency = serializers.CharField(max_length=10, required=False, allow_blank=True)
    timezone = serializers.CharField(max_length=50, required=False, allow_blank=True)


class CurrentUserUpdateSerializer(serializers.Serializer):
    """Validated partial update for PATCH /auth/me/."""

    username = serializers.CharField(max_length=50, required=False)
    first_name = serializers.CharField(max_length=50, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=50, required=False, allow_blank=True)

    def validate_username(self, value):
        user = self.context['request'].user
        if CustomUser.objects.filter(username=value).exclude(pk=user.pk).exists():
            raise serializers.ValidationError("Username already exists")
        return value


class CurrentUserSerializer(serializers.ModelSerializer):
    """Flattened serializer: user fields + student fields merged into one object."""
    full_name = serializers.ReadOnlyField()
    user_type_display = serializers.ReadOnlyField(source='get_user_type_display_name')
    avatar = serializers.SerializerMethodField()
    bio = serializers.SerializerMethodField()
    phone_number = serializers.SerializerMethodField()
    university = serializers.SerializerMethodField()
    student_id = serializers.SerializerMethodField()
    two_factor_enabled = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = [
            'id', 'username', 'first_name', 'last_name', 'full_name', 'email',
            'user_type', 'user_type_display', 'is_active', 'is_staff', 'is_superuser',
            'date_joined', 'email_verified', 'avatar',
            'bio', 'phone_number', 'university', 'student_id', 'two_factor_enabled',
        ]
        read_only_fields = fields

    def get_avatar(self, obj):
        try:
            request = self.context.get('request')
            avatar = obj.userprofile.avatar
            if avatar and request:
                return request.build_absolute_uri(avatar.url)
        except Exception:
            pass
        return None

    def _get_student(self, obj):
        try:
            return obj.student_profile
        except Student.DoesNotExist:
            return None

    def get_bio(self, obj):
        s = self._get_student(obj)
        return s.bio if s else ''

    def get_phone_number(self, obj):
        s = self._get_student(obj)
        return s.phone_number if s else ''

    def get_university(self, obj):
        s = self._get_student(obj)
        return s.university if s else ''

    def get_student_id(self, obj):
        s = self._get_student(obj)
        return s.student_id if s else None

    def get_two_factor_enabled(self, obj):
        return bool(obj.two_factor_enabled)
