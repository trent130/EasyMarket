import logging
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, models
from django.db import transaction as db_transaction
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

# A refund in one of these states is still "open": the money has not been
# decided yet. At most one open refund may exist per order.
OPEN_REFUND_STATUSES = ('pending', 'approved')


class ShippingAddress(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    email = models.EmailField()
    phone = models.CharField(max_length=15)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=100)
    postal_code = models.CharField(max_length=20)
    is_default = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = 'Shipping addresses'

    def __str__(self):
        return f'{self.first_name} {self.last_name} — {self.address}, {self.city}'


class Order(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('shipped', 'Shipped'),
        ('delivered', 'Delivered'),
        ('canceled', 'Canceled'),
        ('refunded', 'Refunded'),
        ('returned', 'Returned'),
    )
    PAYMENT_CHOICES = [
        ('MPESA', 'M-Pesa'),
        ('CASH', 'Cash on Delivery'),
    ]

    # Financial record: deleting the account must not delete its orders.
    # Account deletion is blocked while orders exist (users.services); this
    # SET_NULL is the defense in depth if a row is deleted anyway.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    reference = models.CharField(max_length=20, unique=True, blank=True)
    shipping_address = models.ForeignKey(ShippingAddress, on_delete=models.PROTECT, null=True)
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99')),
        ],
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    cancellation_reason = models.TextField(blank=True, default='')
    payment_method = models.CharField(max_length=20, choices=PAYMENT_CHOICES)
    payment_status = models.BooleanField(default=False)
    payment_date = models.DateTimeField(null=True, blank=True)
    # Whether this order currently holds a stock reservation. Persisted so a
    # release can never run twice and steal another order's reservation.
    stock_reserved = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        username = self.user.username if self.user else 'unknown'
        return f'Order #{self.id} — {username}'

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = uuid.uuid4().hex[:12].upper()
        super().save(*args, **kwargs)

    @property
    def is_paid(self):
        return self.payment_status

    @property
    def can_request_refund(self):
        if self.status != 'delivered' or not self.is_paid:
            return False
        if Refund.objects.filter(
            order=self, status__in=OPEN_REFUND_STATUSES
        ).exists():
            return False
        # A completed reversal can leave the order paid and delivered (a
        # refund_required charge, or a partial refund); the transaction is
        # then the source of truth that the money already went back.
        return not self.transactions.filter(status='refunded').exists()

    def send_cancellation_notification(self):
        pass

    def send_delivery_confirmation(self):
        pass

    def generate_invoice(self):
        return b'PDF content'

    def open_refund_request(self):
        """The order's pending or approved refund, if any."""
        return (
            Refund.objects
            .filter(order=self, status__in=OPEN_REFUND_STATUSES)
            .order_by('created_at', 'id')
            .first()
        )

    def get_or_create_refund_request(self, reason):
        """Return ``(refund, created)`` for the order's single open request.

        Concurrent callers race on the insert; the partial unique constraint
        on Refund lets exactly one win and the loser resolves to the winner's
        row instead of creating a duplicate.
        """
        existing = self.open_refund_request()
        if existing is not None:
            return existing, False
        try:
            with db_transaction.atomic():
                return Refund.objects.create(order=self, reason=reason), True
        except IntegrityError:
            refund = self.open_refund_request()
            if refund is None:
                raise
            return refund, False

    def create_refund_request(self, reason):
        refund, _ = self.get_or_create_refund_request(reason)
        return refund

    def release_reserved_stock(self):
        """Release the stock reserved for this order's items.

        Idempotent per order: the ``stock_reserved`` flag is checked and
        cleared while the order row is locked, so calling this twice cannot
        release another order's reservation. The flag is only cleared when
        every line was released; failures are logged and leave it set so the
        inconsistency can be reconciled.
        """
        from django.db import transaction as db_transaction

        with db_transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=self.pk)
            if not locked.stock_reserved:
                return 0
            released = 0
            failed = []
            # Consistent product order avoids deadlocks with concurrent
            # releases of overlapping orders.
            for item in locked.items.select_related('product').order_by('product_id'):
                try:
                    if item.product.release_stock(item.quantity):
                        released += 1
                    else:
                        failed.append(item.product_id)
                except ValidationError:
                    failed.append(item.product_id)
                    logger.exception(
                        'Could not release stock for product %s on order %s',
                        item.product_id,
                        locked.pk,
                    )
            if failed:
                logger.error(
                    'Order %s keeps its reservation flag: %s line(s) not '
                    'released (products %s).',
                    locked.pk,
                    len(failed),
                    failed,
                )
                return released
            locked.stock_reserved = False
            locked.save(update_fields=['stock_reserved'])
            self.stock_reserved = False
            return released

    def consume_reserved_stock(self):
        """Turn this order's reservation into a completed sale.

        For every item both ``stock`` and ``reserved_stock`` drop by the
        ordered quantity. Idempotent per order through the ``stock_reserved``
        flag, which is only cleared when every line was consumed.
        """
        from django.db import transaction as db_transaction

        from products.models import Product

        with db_transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=self.pk)
            if not locked.stock_reserved:
                return 0
            consumed = 0
            failed = []
            for item in locked.items.order_by('product_id'):
                updated = Product.objects.filter(
                    id=item.product_id,
                    stock__gte=item.quantity,
                    reserved_stock__gte=item.quantity,
                ).update(
                    stock=F('stock') - item.quantity,
                    reserved_stock=F('reserved_stock') - item.quantity,
                    last_stock_update=timezone.now(),
                )
                if updated:
                    consumed += 1
                else:
                    failed.append(item.product_id)
            if failed:
                logger.error(
                    'Order %s keeps its reservation flag: %s line(s) not '
                    'consumed (products %s).',
                    locked.pk,
                    len(failed),
                    failed,
                )
                return consumed
            locked.stock_reserved = False
            locked.save(update_fields=['stock_reserved'])
            self.stock_reserved = False
            return consumed


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('products.Product', on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        verbose_name_plural = 'Order items'


class Refund(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    # Refunds are money evidence: never delete them by deleting their order.
    order = models.ForeignKey(Order, on_delete=models.PROTECT)
    reason = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One open refund per order, enforced by the database so two
            # concurrent requests cannot both insert. Rejected and paid-out
            # rows are outside the condition and may accumulate as history.
            models.UniqueConstraint(
                fields=['order'],
                condition=models.Q(status__in=OPEN_REFUND_STATUSES),
                name='unique_open_refund_per_order',
            ),
        ]

    def __str__(self):
        return f'Refund for Order #{self.order_id} — {self.status}'
