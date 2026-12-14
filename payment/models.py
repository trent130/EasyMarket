from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class Transaction(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('refund_pending', 'Refund pending'),
        ('refunded', 'Refunded'),
    ]
    PAYMENT_METHODS = [
        ('MPESA', 'M-Pesa'),
        ('CASH', 'Cash on Delivery'),
    ]
    # Add missing fields that caused the errors
    transaction_id = models.CharField(max_length=100, unique=True)
    merchant_request_id = models.CharField(max_length=100, blank=True, null=True)
    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHODS,
        default='MPESA'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transactions',
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ]
    )
    phone_number = models.CharField(max_length=15)
    # Not unique: a failed attempt must not block retrying the same order.
    reference = models.CharField(max_length=50)
    description = models.CharField(max_length=100)
    # Assigned only after the provider accepts the STK push, so the row can be
    # created (and locked) before the provider call.
    checkout_request_id = models.CharField(
        max_length=50, unique=True, null=True, blank=True
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    # M-Pesa receipt number from the successful STK callback. Required to
    # issue a real reversal (refunds cannot use our internal UUID).
    mpesa_receipt = models.CharField(max_length=50, blank=True, default='')
    # Daraja ConversationID of an in-flight reversal, used to match the
    # asynchronous reversal result callback.
    reversal_conversation_id = models.CharField(
        max_length=100, blank=True, default=''
    )
    # Daraja OriginatorConversationID of the same reversal: callbacks may
    # carry either id, so both must be tracked.
    reversal_originator_conversation_id = models.CharField(
        max_length=100, blank=True, default=''
    )
    # Amount of the in-flight reversal; a partial refund must not mark the
    # whole transaction refunded.
    refund_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # Set when the provider took money for a charge that can never pay its
    # order (late success after cancel/delete, duplicate charge). The refund
    # endpoint accepts these transactions without touching the order.
    refund_required = models.BooleanField(default=False)
    # Cumulative total already reversed. Partial refunds add up here so a
    # second refund can never exceed what was actually paid.
    refunded_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0.00')
    )
    timestamp = models.DateTimeField(auto_now_add=True)  # Renamed from created_at
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.reference} - {self.amount}"


class PaymentAuditLog(models.Model):
    """Append-only trail for sensitive payment state changes (e.g. refunds)."""

    transaction = models.ForeignKey(
        Transaction,
        on_delete=models.PROTECT,
        related_name='audit_logs',
        null=True,
        blank=True,
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payment_audit_logs',
    )
    action = models.CharField(max_length=50)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.action} - {self.transaction_id}"
