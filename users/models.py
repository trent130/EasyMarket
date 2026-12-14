import secrets
import string
import uuid

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from .utils.crypto import decrypt_secret, encrypt_secret


# Custom user manager
class CustomUserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("Email must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('user_type', 'admin')
        return self.create_user(email, password, **extra_fields)

# Custom user model
class CustomUser(AbstractBaseUser, PermissionsMixin):
    USER_TYPES = (
        ('admin', 'Admin'),
        ('student', 'Student'),
        ('customer', 'Customer'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, db_index=True)
    username = models.CharField(max_length=50, unique=True, db_index=True)
    first_name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)
    user_type = models.CharField(max_length=10, choices=USER_TYPES, default='student', db_index=True)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(auto_now_add=True)
    last_login = models.DateTimeField(blank=True, null=True)
    reset_token = models.CharField(max_length=100, blank=True, default='')
    reset_token_expiry = models.DateTimeField(null=True, blank=True)
    email_verified = models.BooleanField(default=False)
    email_verification_token = models.CharField(max_length=100, blank=True, default='')
    # Incremented whenever every outstanding JWT for the user must be revoked
    # (password reset/change). Tokens carry this value as a claim.
    token_version = models.PositiveIntegerField(default=0)

    # Two-factor authentication lives on the identity model so every role
    # (admin, customer, student) can use it.
    two_factor_enabled = models.BooleanField(default=False, db_index=True)
    # Encrypted at rest (see users.utils.crypto); 255 chars fits a Fernet token.
    two_factor_secret = models.CharField(max_length=255, blank=True, null=True)
    # List of Django password-hasher digests, one per unused backup code.
    backup_codes = models.JSONField(default=list, blank=True)
    two_factor_created_at = models.DateTimeField(null=True, blank=True)
    two_factor_last_used_at = models.DateTimeField(null=True, blank=True)

    objects = CustomUserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ['username', 'first_name']

    class Meta:
        db_table = 'custom_user'
        indexes = [
            models.Index(fields=['email']),
            models.Index(fields=['username']),
            models.Index(fields=['user_type']),
            models.Index(fields=['date_joined']),
        ]

    def __str__(self):
        return self.email
    
    @property
    def full_name(self):
        """Return the user's full name"""
        return f"{self.first_name} {self.last_name}".strip()
    
    def get_user_type_display_name(self):
        """Get the display name for user type"""
        return dict(self.USER_TYPES).get(self.user_type, self.user_type)

    def generate_backup_codes(self, count=8):
        """Generate one-time backup codes, storing only their hashes.

        Returns the plaintext codes so they can be shown to the user once.
        """
        alphabet = string.ascii_uppercase + string.digits
        codes = [
            ''.join(secrets.choice(alphabet) for _ in range(8))
            for _ in range(count)
        ]
        self.backup_codes = [make_password(code) for code in codes]
        self.save(update_fields=['backup_codes'])
        return codes

    def verify_backup_code(self, code):
        """Verify and consume a backup code (single use, constant-time compare)."""
        if not code:
            return False
        from django.db import transaction

        with transaction.atomic():
            # Row lock makes the consume atomic: two concurrent requests with
            # the same code cannot both succeed.
            user = CustomUser.objects.select_for_update().get(pk=self.pk)
            for hashed in list(user.backup_codes):
                try:
                    matches = check_password(code, hashed)
                except ValueError:
                    # Legacy plaintext entry that is not a valid hash.
                    matches = False
                if matches:
                    user.backup_codes = [
                        h for h in user.backup_codes if h != hashed
                    ]
                    user.save(update_fields=['backup_codes'])
                    self.backup_codes = user.backup_codes
                    return True
        return False

    def set_totp_secret(self, secret):
        """Store the TOTP secret encrypted at rest."""
        self.two_factor_secret = encrypt_secret(secret)

    def get_totp_secret(self):
        """Return the decrypted TOTP secret (or None when unset)."""
        return decrypt_secret(self.two_factor_secret)

    def is_2fa_enabled(self):
        """Check if 2FA is enabled for this account."""
        return self.two_factor_enabled

# UserProfile model
class UserProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    avatar = models.ImageField(upload_to='avatars/', default='avatars/default.jpg')

    def __str__(self):
        return self.user.username

# Student model
class Student(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='student_profile')
    bio = models.TextField(blank=True, max_length=500)
    phone_number = models.CharField(max_length=15, blank=True)
    date_of_birth = models.DateField(blank=True, null=True)
    university = models.CharField(max_length=100, blank=True)
    student_id = models.CharField(max_length=20, blank=True, unique=True, null=True)
    
    # Timestamps
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'student_profile'
        indexes = [
            models.Index(fields=['student_id']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        return f'{self.user.full_name} (Student)'
    
    @property
    def full_name(self):
        """Return the student's full name from user"""
        return self.user.full_name
    
    @property
    def email(self):
        """Return the student's email from user"""
        return self.user.email

# User notification and display preferences
class UserPreferences(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='preferences')
    email_notifications = models.BooleanField(default=True)
    push_notifications = models.BooleanField(default=True)
    dark_mode = models.BooleanField(default=False)
    language = models.CharField(max_length=10, default='en')
    currency = models.CharField(max_length=10, default='KES')
    timezone = models.CharField(max_length=50, default='Africa/Nairobi')
    security_questions = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = 'user_preferences'

    def __str__(self):
        return f'{self.user.username} preferences'


class UserSession(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='user_sessions')
    jti = models.CharField(max_length=36, unique=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_active = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        db_table = 'user_session'
        ordering = ['-last_active']

    def __str__(self):
        return f'{self.user.username} session ({self.jti[:8]})'


# Signal to create profiles automatically
@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_related_profiles(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)
        UserPreferences.objects.create(user=instance)
        if instance.user_type == 'student' and not instance.is_superuser:
            Student.objects.create(user=instance)
    else:
        try:
            if hasattr(instance, 'userprofile'):
                instance.userprofile.save()
        except UserProfile.DoesNotExist:
            pass
