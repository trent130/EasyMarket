from django.conf import settings
from django.db import models


class CalendarEvent(models.Model):
    """A dated event (launch, sale, promotion…) owned by a single user."""

    class EventType(models.TextChoices):
        PRODUCT_LAUNCH = 'product_launch', 'Product launch'
        SALE = 'sale', 'Sale'
        PROMOTION = 'promotion', 'Promotion'
        OTHER = 'other', 'Other'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='calendar_events',
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    date = models.DateField()
    event_type = models.CharField(
        max_length=20,
        choices=EventType.choices,
        default=EventType.OTHER,
    )
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='calendar_events',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'id']

    def __str__(self):
        return f'{self.title} ({self.date})'
