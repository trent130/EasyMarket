from django import forms
from django.contrib import admin, messages
from django.contrib.admin.options import ActionLocation
from django.db import transaction as db_transaction
from django.db.models.deletion import ProtectedError
from django.http import HttpResponseRedirect
from django.urls import reverse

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
    actions = ['delete_selected_orders']

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        actions = super().get_actions(request, action_location)
        # Replaced by delete_selected_orders, which reports what it skipped.
        actions.pop('delete_selected', None)
        return actions

    @admin.action(permissions=['delete'], description='Delete selected orders')
    def delete_selected_orders(self, request, queryset):
        deleted, skipped = self._delete_guarded(queryset)
        self.message_user(
            request,
            f'{deleted} order(s) deleted; {skipped} skipped '
            '(payment in progress or refundable).',
        )

    def _delete_guarded(self, queryset):
        """Delete only orders the API would also let go of."""
        deleted = skipped = 0
        for order in queryset:
            try:
                with db_transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    _expire_stale_attempts(locked)
                    if (
                        _active_payment_attempts(locked).exists()
                        or _has_refundable_charge(locked)
                    ):
                        skipped += 1
                        continue
                    if locked.status != 'canceled':
                        locked.release_reserved_stock()
                    locked.delete()
                    deleted += 1
            except ProtectedError:
                # Refund rows are PROTECTed; the atomic block rolled the
                # stock release back too.
                skipped += 1
        return deleted, skipped

    def delete_queryset(self, request, queryset):
        self._delete_guarded(queryset)

    def delete_model(self, request, obj):
        try:
            with db_transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=obj.pk)
                _expire_stale_attempts(locked)
                if (
                    _active_payment_attempts(locked).exists()
                    or _has_refundable_charge(locked)
                ):
                    # The guards can trip after the confirmation page was
                    # rendered; response_delete() reports this instead of
                    # the stock "deleted successfully".
                    request._order_delete_blocked = (
                        'Order kept: payment in progress or refundable.'
                    )
                    return
                if locked.status != 'canceled':
                    locked.release_reserved_stock()
                super().delete_model(request, locked)
        except ProtectedError:
            request._order_delete_blocked = (
                'Order kept: refund records reference it.'
            )

    def response_delete(self, request, obj_display, obj_id):
        blocked = getattr(request, '_order_delete_blocked', None)
        if blocked is None:
            return super().response_delete(request, obj_display, obj_id)
        self.message_user(request, blocked, messages.WARNING)
        return HttpResponseRedirect(
            reverse(
                f'admin:{self.opts.app_label}_{self.opts.model_name}_changelist',
                current_app=self.admin_site.name,
            )
        )

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        with db_transaction.atomic():
            # Serialise with the cancel API, which locks the same row.
            previous_status = (
                Order.objects.select_for_update()
                .filter(pk=obj.pk)
                .values_list('status', flat=True)
                .first()
            )
            super().save_model(request, obj, form, change)
            if previous_status != 'canceled' and obj.status == 'canceled':
                _expire_stale_attempts(obj)
                obj.release_reserved_stock()
                _queue_refund_after_cancel(obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and (
            _active_payment_attempts(obj).exists()
            or _has_refundable_charge(obj)
            or Refund.objects.filter(order=obj).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)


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
