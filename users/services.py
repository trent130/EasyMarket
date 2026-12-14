"""Account lifecycle services.

Deleting a user must never delete money evidence (orders, transactions,
refunds, payment audit logs). These helpers are the single entry point used by
the admin and by code that needs to retire an account:

- ``delete_user`` raises ``ProtectedUserError`` when financial history exists.
- ``deactivate_user`` / ``anonymize_user`` are the alternative: the account can
  no longer sign in and personal data is removed, while the financial rows
  (and their foreign keys) stay intact.
"""
from django.db import transaction
from django.db.models.deletion import ProtectedError

from .utils.sessions import revoke_user_tokens


class ProtectedUserError(Exception):
    """The user has financial history and must not be deleted."""


def financial_history(user):
    """Map record kind -> count of financial records tied to ``user``."""
    from orders.models import Order, Refund
    from payment.models import PaymentAuditLog, Transaction

    return {
        'orders': Order.objects.filter(user=user).count(),
        'transactions': Transaction.objects.filter(user=user).count(),
        'refund requests': Refund.objects.filter(order__user=user).count(),
        'payment audit logs': PaymentAuditLog.objects.filter(actor=user).count(),
    }


def has_financial_history(user):
    return any(financial_history(user).values())


@transaction.atomic
def delete_user(user):
    """Delete ``user`` unless financial records reference them."""
    history = financial_history(user)
    if any(history.values()):
        details = ', '.join(
            f'{count} {kind}' for kind, count in history.items() if count
        )
        raise ProtectedUserError(
            f'User {user.pk} has financial history ({details}) and cannot be '
            'deleted. Deactivate or anonymize the account instead.'
        )
    try:
        user.delete()
    except ProtectedError as exc:
        # E.g. a seller whose product is referenced by order items: the
        # database refuses the cascade, so report it like any other block
        # instead of letting the admin 500.
        raise ProtectedUserError(
            f'User {user.pk} is referenced by protected records (orders, '
            'refunds, payments or sold products) and cannot be deleted. '
            'Deactivate or anonymize the account instead.'
        ) from exc


@transaction.atomic
def deactivate_user(user):
    """Sign the account out everywhere and keep it (financial rows stay linked)."""
    user.is_active = False
    user.save(update_fields=['is_active'])
    revoke_user_tokens(user)
    return user


@transaction.atomic
def anonymize_user(user):
    """Strip personal data but keep the row so financial records stay linked."""
    user.email = f'deleted-{user.pk}@invalid.local'
    user.username = f'deleted-{user.pk}'
    user.first_name = ''
    user.last_name = ''
    user.reset_token = ''
    user.reset_token_expiry = None
    user.email_verified = False
    user.email_verification_token = ''
    user.is_active = False
    user.set_unusable_password()
    user.two_factor_enabled = False
    user.two_factor_secret = None
    user.backup_codes = []
    user.two_factor_created_at = None
    user.two_factor_last_used_at = None
    user.save()

    student = getattr(user, 'student_profile', None)
    if student is not None:
        student.bio = ''
        student.phone_number = ''
        student.date_of_birth = None
        student.university = ''
        student.student_id = None
        student.save()

    profile = getattr(user, 'userprofile', None)
    if profile is not None:
        profile.avatar = 'avatars/default.jpg'
        profile.save(update_fields=['avatar'])

    preferences = getattr(user, 'preferences', None)
    if preferences is not None:
        preferences.security_questions = []
        preferences.save(update_fields=['security_questions'])

    revoke_user_tokens(user)
    return user
