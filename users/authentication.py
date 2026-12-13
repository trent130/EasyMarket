from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

CustomUser = get_user_model()

class EmailOrUsernameModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(CustomUser.USERNAME_FIELD)
        if username is None or password is None:
            return None
        # One query for either identifier. Ordering by pk makes the collision
        # case (one user's username equals another user's email) deterministic
        # and identical to the pre-auth lockout resolver in utils.lockout.
        user = CustomUser.objects.filter(
            Q(username=username) | Q(email=username)
        ).order_by('pk').first()
        if user is None:
            # Run the password hasher anyway so a missing account takes the
            # same time as a wrong password (prevents enumeration by timing).
            CustomUser().set_password(password)
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    def get_user(self, user_id):
        try:
            user = CustomUser.objects.get(pk=user_id)
            return user if self.user_can_authenticate(user) else None
        except CustomUser.DoesNotExist:
            return None


class TokenVersionJWTAuthentication(JWTAuthentication):
    """JWT authentication that rejects tokens issued before a revocation."""

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if validated_token.get('token_version', 0) != getattr(user, 'token_version', 0):
            raise AuthenticationFailed('Token has been revoked', code='token_revoked')
        return user
