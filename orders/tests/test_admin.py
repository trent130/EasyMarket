
import pytest

from orders.models import Order, Refund
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
    ShippingAddressFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestOrderAdminGuards:
    """The Django admin must enforce the same payment guards as the API."""

    @staticmethod
    def _form_class(user, order):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory

        from orders.admin import OrderAdmin

        request = RequestFactory().get('/admin/orders/order/')
        request.user = user
        return OrderAdmin(Order, AdminSite()).get_form(
            request, obj=order, change=True
        )

    @staticmethod
    def _form_data(order, shipping_address_id=''):
        return {
            'user': order.user_id,
            'reference': order.reference,
            'shipping_address': shipping_address_id,
            'status': 'canceled',
            'cancellation_reason': 'Staff decision',
            'payment_method': order.payment_method,
            'notes': '',
        }

    def test_admin_cannot_cancel_an_order_with_a_pending_payment(self):
        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        order = OrderFactory(user=staff, status='pending')
        TransactionFactory(user=staff, order=order, status='pending')

        form = self._form_class(staff, order)(
            instance=order, data=self._form_data(order)
        )

        assert not form.is_valid()
        assert 'status' in form.errors

    def test_admin_can_cancel_an_order_without_a_pending_payment(self):
        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        order = OrderFactory(user=staff, status='pending')
        shipping = ShippingAddressFactory(user=staff)

        form = self._form_class(staff, order)(
            instance=order, data=self._form_data(order, shipping.pk)
        )

        assert form.is_valid(), form.errors

    def test_admin_money_fields_are_read_only(self):
        from orders.admin import OrderAdmin

        assert {
            'total_amount', 'payment_status', 'payment_date', 'stock_reserved',
        } <= set(OrderAdmin.readonly_fields)

    def test_admin_cannot_delete_a_paid_order(self):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory

        from orders.admin import OrderAdmin

        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        request = RequestFactory().get('/')
        request.user = staff
        order = OrderFactory(user=staff, payment_status=True)

        model_admin = OrderAdmin(Order, AdminSite())
        assert model_admin.has_delete_permission(request, order) is False


class TestOrderAdminDelete:
    """Admin deletes must follow the same payment rules as the API."""

    def _create_order(self, jwt_client_factory, staff, product, quantity=2):
        created = jwt_client_factory(staff).post(
            '/api/orders/orders/',
            {
                'items': [{'product_id': product.id, 'quantity': quantity}],
                'payment_method': 'MPESA',
            },
            content_type='application/json',
        )
        assert created.status_code == 201
        return Order.objects.get(id=created.json()['id'])

    def test_bulk_delete_keeps_an_order_with_a_live_attempt(
        self, client, jwt_client_factory
    ):
        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        product = ProductFactory(stock=5)
        order = self._create_order(jwt_client_factory, staff, product)
        TransactionFactory(user=staff, order=order, status='pending')

        client.force_login(staff)
        response = client.post(
            '/admin/orders/order/',
            {
                'action': 'delete_selected_orders',
                '_selected_action': [order.id],
            },
        )

        assert response.status_code in (200, 302)
        assert Order.objects.filter(id=order.id).exists()
        product.refresh_from_db()
        assert product.reserved_stock == 2

    def test_bulk_delete_releases_stock(self, client, jwt_client_factory):
        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        product = ProductFactory(stock=5)
        order = self._create_order(jwt_client_factory, staff, product)

        client.force_login(staff)
        response = client.post(
            '/admin/orders/order/',
            {
                'action': 'delete_selected_orders',
                '_selected_action': [order.id],
            },
        )

        assert response.status_code in (200, 302)
        assert not Order.objects.filter(id=order.id).exists()
        product.refresh_from_db()
        assert product.reserved_stock == 0

    def test_bulk_delete_keeps_an_order_with_a_refund(self, client, jwt_client_factory):
        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        product = ProductFactory(stock=5)
        order = self._create_order(jwt_client_factory, staff, product)
        Refund.objects.create(order=order, reason='Customer request')

        client.force_login(staff)
        response = client.post(
            '/admin/orders/order/',
            {
                'action': 'delete_selected_orders',
                '_selected_action': [order.id],
            },
        )

        assert response.status_code in (200, 302)
        assert Order.objects.filter(id=order.id).exists()
        # The stock release was rolled back together with the failed delete.
        product.refresh_from_db()
        assert product.reserved_stock == 2

    @staticmethod
    def _admin_request(staff):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        request = RequestFactory().post('/admin/orders/order/')
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_single_delete_race_reports_only_the_warning(self):
        """A refund created after the confirmation page must not also
        produce the stock 'deleted successfully' message."""
        from django.contrib.admin.sites import AdminSite

        from orders.admin import OrderAdmin

        staff = CustomUserFactory(is_staff=True, is_superuser=True)
        order = OrderFactory(user=staff)
        Refund.objects.create(order=order, reason='Customer request')
        request = self._admin_request(staff)
        model_admin = OrderAdmin(Order, AdminSite())

        model_admin.delete_model(request, order)
        response = model_admin.response_delete(request, str(order), order.pk)

        assert response.status_code == 302
        assert Order.objects.filter(pk=order.pk).exists()
        assert [str(message) for message in request._messages] == [
            'Order kept: refund records reference it.'
        ]
