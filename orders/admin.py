from django import forms
from django.contrib import admin

from .models import Order, OrderItem, Refund, ShippingAddress
from .views import (
    _active_payment_attempts,
    _expire_stale_attempts,
    _has_refundable_charge,
    _queue_refund_after_cancel,
)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0


class OrderAdminForm(forms.ModelForm):
    """Reject the same status changes the API rejects."""

    class Meta:
        model = Order
        fields = '__all__'

    def clean_status(self):
        status = self.cleaned_data['status']
        if (
            self.instance.pk
            and status == 'canceled'
            and self.instance.status != 'canceled'
            and _active_payment_attempts(self.instance).exists()
        ):
            raise forms.ValidationError(
                'Cannot cancel an order with a payment in progress.'
            )
        return status


class OrderAdmin(admin.ModelAdmin):
    form = OrderAdminForm
    list_display = ('id', 'user', 'status', 'created_at', 'total_amount')
    list_filter = ('status', 'created_at')
    search_fields = ['user__username', 'reference']
    ordering = ['-created_at']
    # Money and reservation state are only written by the payment flows.
    readonly_fields = [
        'created_at', 'updated_at', 'total_amount', 'payment_status',
        'payment_date', 'stock_reserved',
    ]
    inlines = [OrderItemInline]

    def save_model(self, request, obj, form, change):
        previous_status = None
        if change:
            previous_status = (
                Order.objects.filter(pk=obj.pk)
                .values_list('status', flat=True)
                .first()
            )
        super().save_model(request, obj, form, change)
        if previous_status != 'canceled' and obj.status == 'canceled':
            _expire_stale_attempts(obj)
            obj.release_reserved_stock()
            _queue_refund_after_cancel(obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and _has_refundable_charge(obj):
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        protected = [
            order.pk for order in queryset if _has_refundable_charge(order)
        ]
        super().delete_queryset(request, queryset.exclude(pk__in=protected))


class ShippingAddressAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'first_name', 'last_name', 'address', 'city', 'postal_code')
    list_filter = ('user', 'city')
    search_fields = ['user__username', 'address']


class RefundAdmin(admin.ModelAdmin):
    list_display = ('id', 'order', 'status', 'created_at')
    list_filter = ('status', 'created_at')
    list_editable = ('status',)
    search_fields = ['order__id', 'order__user__username', 'reason']
    readonly_fields = ['created_at']


admin.site.register(Order, OrderAdmin)
admin.site.register(ShippingAddress, ShippingAddressAdmin)
admin.site.register(Refund, RefundAdmin)
