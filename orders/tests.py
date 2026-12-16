import importlib
from datetime import datetime
from datetime import timezone as dt_timezone
from decimal import Decimal

import pytest
from django.apps import apps as django_apps
from django.db import IntegrityError, connection, migrations, models
from django.db import transaction as db_transaction

from marketplace.models import CartItem
from orders.models import Order, Refund
from products.models import Product
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
    ShippingAddressFactory,
    StudentFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestOrderModel:
    def test_is_paid_true(self):
        order = OrderFactory(payment_status=True)
        assert order.is_paid is True

    def test_is_paid_false(self):
        order = OrderFactory(payment_status=False)
        assert order.is_paid is False

    def test_str(self):
        order = OrderFactory()
        assert str(order) == f"Order #{order.id} — {order.user.username}"

    def test_negative_total_rejected(self):
        order = OrderFactory.build(total_amount=Decimal("-50.00"))
        with pytest.raises(Exception):
            order.full_clean()

    def test_can_request_refund_delivered_and_paid(self):
        order = OrderFactory(status='delivered', payment_status=True)
        assert order.can_request_refund is True

    def test_cannot_request_refund_unpaid(self):
        order = OrderFactory(status='delivered', payment_status=False)
        assert order.can_request_refund is False

    def test_cannot_request_refund_wrong_status(self):
        order = OrderFactory(status='pending', payment_status=True)
        assert order.can_request_refund is False

    def test_cannot_request_refund_canceled(self):
        order = OrderFactory(status='canceled', payment_status=True)
        assert order.can_request_refund is False

    def test_cannot_request_refund_while_a_refund_is_open(self):
        order = OrderFactory(status='delivered', payment_status=True)
        Refund.objects.create(order=order, reason='Defective item')
        assert order.can_request_refund is False

    def test_cannot_request_refund_after_the_refund_completed(self):
        order = OrderFactory(status='delivered', payment_status=True)
        TransactionFactory(user=order.user, order=order, status='refunded')
        assert order.can_request_refund is False

    def test_can_request_refund_after_a_rejected_refund(self):
        order = OrderFactory(status='delivered', payment_status=True)
        Refund.objects.create(
            order=order, reason='Defective item', status='rejected'
        )
        assert order.can_request_refund is True

    def test_create_refund_request(self):
        order = OrderFactory(status='delivered', payment_status=True)
        refund = order.create_refund_request(reason="Defective item")
        assert refund.order == order
        assert refund.reason == "Defective item"
        assert refund.status == 'pending'

    def test_generate_invoice_returns_bytes(self):
        order = OrderFactory()
        OrderItemFactory(order=order, quantity=2, price=Decimal("50.00"))
        invoice = order.generate_invoice()
        assert isinstance(invoice, bytes)
        assert len(invoice) > 0

    def test_generate_invoice_with_order_items(self):
        order = OrderFactory(total_amount=Decimal("150.00"))
        OrderItemFactory(order=order, quantity=1, price=Decimal("100.00"))
        OrderItemFactory(order=order, quantity=1, price=Decimal("50.00"))
        invoice = order.generate_invoice()
        assert isinstance(invoice, bytes)


class TestStockReservation:
    def test_release_is_idempotent_and_cannot_steal_another_orders_stock(self):
        product = ProductFactory(stock=10)
        user = CustomUserFactory()
        order_a = OrderFactory(user=user, stock_reserved=True)
        order_b = OrderFactory(user=user, stock_reserved=True)
        OrderItemFactory(order=order_a, product=product, quantity=5)
        OrderItemFactory(order=order_b, product=product, quantity=5)
        product.reserve_stock(5)
        product.reserve_stock(5)

        order_a.release_reserved_stock()
        order_a.release_reserved_stock()

        product.refresh_from_db()
        order_a.refresh_from_db()
        order_b.refresh_from_db()
        assert product.reserved_stock == 5
        assert order_a.stock_reserved is False
        assert order_b.stock_reserved is True

    def test_release_keeps_flag_when_a_line_cannot_be_released(self):
        product_a = ProductFactory(stock=10)
        product_b = ProductFactory(stock=10)
        order = OrderFactory(stock_reserved=True)
        OrderItemFactory(order=order, product=product_a, quantity=2)
        OrderItemFactory(order=order, product=product_b, quantity=2)
        product_a.reserve_stock(2)
        product_b.reserve_stock(2)
        # product_b lost one unit of its reservation elsewhere.
        Product.objects.filter(pk=product_b.pk).update(reserved_stock=1)

        released = order.release_reserved_stock()

        order.refresh_from_db()
        product_a.refresh_from_db()
        product_b.refresh_from_db()
        assert released == 1
        assert product_a.reserved_stock == 0
        # The failed line is neither swallowed nor followed by clearing the
        # flag: the order keeps it for reconciliation.
        assert product_b.reserved_stock == 1
        assert order.stock_reserved is True

    def test_consume_reservation_is_idempotent(self):
        product = ProductFactory(stock=10)
        order = OrderFactory(stock_reserved=True)
        OrderItemFactory(order=order, product=product, quantity=2)
        product.reserve_stock(2)

        order.consume_reserved_stock()
        order.consume_reserved_stock()

        product.refresh_from_db()
        order.refresh_from_db()
        assert product.stock == 8
        assert product.reserved_stock == 0
        assert order.stock_reserved is False


class TestShippingAddress:
    def test_default_shipping_address(self):
        addr = ShippingAddressFactory(is_default=True)
        assert addr.is_default is True


class TestOrderItem:
    def test_order_item_creation(self):
        item = OrderItemFactory(quantity=2)
        assert item.quantity == 2
        assert item.price > 0


class TestRefund:
    def test_default_status(self):
        order = OrderFactory()
        refund = Refund.objects.create(order=order, reason="Damaged")
        assert refund.status == 'pending'

    def test_database_allows_only_one_open_refund_per_order(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First')

        with pytest.raises(IntegrityError):
            with db_transaction.atomic():
                Refund.objects.create(order=order, reason='Second')

    def test_rejected_refund_does_not_block_a_new_open_one(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First', status='rejected')

        refund = Refund.objects.create(order=order, reason='Second')

        assert refund.status == 'pending'

    def test_get_or_create_resolves_a_lost_insert_race(self, monkeypatch):
        order = OrderFactory()
        winner = Refund.objects.create(order=order, reason='First')
        real_open = Order.open_refund_request
        reads = []

        def stale_then_real(self):
            # The losing request checked before the winner committed.
            if not reads:
                reads.append(self.pk)
                return None
            return real_open(self)

        monkeypatch.setattr(Order, 'open_refund_request', stale_then_real)

        refund, created = order.get_or_create_refund_request('Second')

        assert refund.pk == winner.pk
        assert created is False
        assert Refund.objects.filter(order=order).count() == 1


class TestOrderAPI:
    def test_order_list_requires_auth(self, client):
        resp = client.get("/api/orders/orders/")
        assert resp.status_code == 401

    def test_order_list_authenticated(self, client):
        user = CustomUserFactory()
        OrderFactory(user=user)
        OrderFactory(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/orders/orders/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert resp.json()["count"] >= 2

    def test_track_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            f"/api/orders/orders/{order.id}/track/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_create_order(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/orders/orders/",
            {
                "items": [{"product_id": product.id, "quantity": 1}],
                "payment_method": "CASH"
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        if resp.status_code != 201:
            print("CREATE ORDER ERROR:", resp.content.decode()[:1000])
        assert resp.status_code == 201

    def _create_order(self, client, user, product, quantity=1):
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        return client.post(
            "/api/orders/orders/",
            {
                "items": [{"product_id": product.id, "quantity": quantity}],
                "payment_method": "CASH"
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def test_create_order_clears_cart_lines(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = self._create_order(client, user, product)

        assert resp.status_code == 201
        assert not CartItem.objects.filter(cart=cart).exists()

    def test_failed_order_keeps_cart_lines(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=1)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = self._create_order(client, user, product, quantity=2)

        assert resp.status_code == 400
        assert CartItem.objects.filter(cart=cart).exists()

    def test_create_order_reserves_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)

        resp = self._create_order(client, user, product, quantity=2)

        assert resp.status_code == 201
        product.refresh_from_db()
        assert product.reserved_stock == 2
        order = Order.objects.get(id=resp.json()['id'])
        assert order.items.get().quantity == 2

    def test_create_order_rejects_inactive_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, is_active=False)
        orders_before = Order.objects.count()

        resp = self._create_order(client, user, product)

        assert resp.status_code == 400
        product.refresh_from_db()
        assert product.reserved_stock == 0
        assert Order.objects.count() == orders_before

    def test_create_order_rejects_draft_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, is_draft=True)

        resp = self._create_order(client, user, product)

        assert resp.status_code == 400
        product.refresh_from_db()
        assert product.reserved_stock == 0

    def test_create_order_rejects_zero_quantity(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)

        resp = self._create_order(client, user, product, quantity=0)

        assert resp.status_code == 400
        product.refresh_from_db()
        assert product.reserved_stock == 0

    def test_create_order_rejects_insufficient_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=1)
        orders_before = Order.objects.count()

        resp = self._create_order(client, user, product, quantity=2)

        assert resp.status_code == 400
        product.refresh_from_db()
        assert product.reserved_stock == 0
        assert Order.objects.count() == orders_before

    def test_create_order_rejects_own_listing(self, client):
        user = CustomUserFactory()
        product = ProductFactory(student=StudentFactory(user=user), stock=5)
        orders_before = Order.objects.count()

        resp = self._create_order(client, user, product)

        assert resp.status_code == 400
        assert 'items' in resp.json()
        product.refresh_from_db()
        assert product.reserved_stock == 0
        assert Order.objects.count() == orders_before

    def test_cancel_order_releases_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        created = self._create_order(client, user, product, quantity=2)
        assert created.status_code == 201
        order_id = created.json()['id']
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            f"/api/orders/orders/{order_id}/cancel/",
            {"reason": "Changed my mind"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 200
        product.refresh_from_db()
        assert product.reserved_stock == 0

    def test_cancel_releases_reservation_without_changing_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        created = self._create_order(client, user, product, quantity=2)
        assert created.status_code == 201
        order_id = created.json()['id']
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            f"/api/orders/orders/{order_id}/cancel/",
            {"reason": "Changed my mind"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 200
        product.refresh_from_db()
        order = Order.objects.get(id=order_id)
        assert product.stock == 5
        assert product.reserved_stock == 0
        assert order.stock_reserved is False

    def test_delete_order_releases_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        created = self._create_order(client, user, product, quantity=2)
        assert created.status_code == 201
        order_id = created.json()['id']
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.delete(
            f"/api/orders/orders/{order_id}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 204
        product.refresh_from_db()
        assert product.reserved_stock == 0
        assert not Order.objects.filter(id=order_id).exists()

    def test_delete_order_with_refund_returns_400(self, client, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user)
        Refund.objects.create(order=order, reason='Customer request')

        resp = jwt_client_factory(user).delete(f"/api/orders/orders/{order.id}/")

        assert resp.status_code == 400
        assert 'refund' in resp.json()['error'].lower()
        assert Order.objects.filter(id=order.id).exists()
        assert Refund.objects.filter(order=order).exists()

    def test_admin_cannot_cancel_order_with_pending_payment(self, client):
        admin = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=admin, status="pending")
        TransactionFactory(user=admin, order=order, status="pending")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(admin)

        response = client.patch(
            f"/api/orders/orders/{order.id}/",
            {"status": "canceled"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 400
        order.refresh_from_db()
        assert order.status == "pending"

    def test_admin_status_update_to_canceled_releases_stock(self, client):
        admin = CustomUserFactory(is_staff=True)
        product = ProductFactory(stock=5)
        created = self._create_order(client, admin, product, quantity=2)
        assert created.status_code == 201
        order_id = created.json()['id']
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(admin)

        response = client.patch(
            f"/api/orders/orders/{order_id}/",
            {"status": "canceled"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 200
        product.refresh_from_db()
        assert product.reserved_stock == 0

    def test_cancel_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="pending")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Changed my mind"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_cannot_delete_a_paid_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="pending", payment_status=True)
        TransactionFactory(
            user=user, order=order, status="completed", mpesa_receipt="R-PAID"
        )
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.delete(
            f"/api/orders/orders/{order.id}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400
        assert Order.objects.filter(id=order.id).exists()
        assert order.transactions.filter(mpesa_receipt="R-PAID").exists()

    def test_cancel_paid_order_queues_a_refund(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="pending", payment_status=True)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Changed my mind"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert Refund.objects.filter(order=order, status='pending').exists()

    def test_cancel_shipped_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="shipped")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Too late"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_create_order_invalid_product(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/orders/orders/",
            {
                "items": [{"product_id": 99999, "quantity": 1}],
                "payment_method": "CASH"
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_order_detail(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            f"/api/orders/orders/{order.id}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_confirm_delivery_shipped(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="shipped")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/orders/orders/{order.id}/confirm_delivery/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_confirm_delivery_not_shipped(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="pending")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/orders/orders/{order.id}/confirm_delivery/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_update_order(self, client):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status="pending")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.patch(
            f"/api/orders/orders/{order.id}/",
            {"status": "processing"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_staff_update_cannot_change_payment_status(self, client, jwt_client_factory):
        staff = CustomUserFactory(is_staff=True)
        order = OrderFactory(user=staff, payment_status=False)

        response = jwt_client_factory(staff).patch(
            f"/api/orders/orders/{order.id}/",
            {
                "payment_status": True,
                "payment_date": "2024-01-01T00:00:00Z",
            },
            content_type="application/json",
        )

        assert response.status_code == 200
        order.refresh_from_db()
        assert order.payment_status is False
        assert order.payment_date is None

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


class TestOrderListFilters:
    """Query params the frontend sends on the order list endpoint."""

    URL = '/api/orders/orders/'

    def _orders(self, user, **kwargs):
        return OrderFactory(user=user, **kwargs)

    def test_status_filter_narrows_results(self, jwt_client_factory):
        user = CustomUserFactory()
        self._orders(user, status='pending')
        shipped = self._orders(user, status='shipped')
        client = jwt_client_factory(user)

        resp = client.get(self.URL, {'status': 'shipped'})

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [shipped.id]

    def test_status_filter_is_scoped_to_the_user(self, jwt_client_factory):
        user = CustomUserFactory()
        other = CustomUserFactory()
        self._orders(user, status='shipped')
        self._orders(other, status='shipped')
        client = jwt_client_factory(user)

        resp = client.get(self.URL, {'status': 'shipped'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

    def test_invalid_status_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        self._orders(user)
        client = jwt_client_factory(user)

        resp = client.get(self.URL, {'status': 'not-a-status'})

        assert resp.status_code == 400

    def test_search_matches_reference_and_product_title(self, jwt_client_factory):
        user = CustomUserFactory()
        matching = self._orders(user)
        OrderItemFactory(order=matching, product=ProductFactory(title='Calculus Volume 1'))
        self._orders(user)
        client = jwt_client_factory(user)

        by_reference = client.get(self.URL, {'search': matching.reference})
        by_title = client.get(self.URL, {'search': 'Calculus'})

        assert by_reference.status_code == 200
        assert by_reference.json()['count'] == 1
        assert by_title.status_code == 200
        assert [row['id'] for row in by_title.json()['results']] == [matching.id]

    def test_date_range_filters_by_created_at(self, jwt_client_factory):
        user = CustomUserFactory()
        old = self._orders(user)
        recent = self._orders(user)
        Order.objects.filter(pk=old.pk).update(
            created_at=datetime(2024, 1, 10, tzinfo=dt_timezone.utc)
        )
        Order.objects.filter(pk=recent.pk).update(
            created_at=datetime(2024, 6, 15, tzinfo=dt_timezone.utc)
        )
        client = jwt_client_factory(user)

        resp = client.get(
            self.URL, {'start_date': '2024-06-01', 'end_date': '2024-06-30'}
        )

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [recent.id]

    def test_invalid_dates_are_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        self._orders(user)
        client = jwt_client_factory(user)

        assert client.get(self.URL, {'start_date': 'not-a-date'}).status_code == 400
        assert client.get(self.URL, {'end_date': '2024-13-40'}).status_code == 400


    def test_page_size_controls_page_length(self, jwt_client_factory):
        user = CustomUserFactory()
        for _ in range(3):
            self._orders(user)
        client = jwt_client_factory(user)

        resp = client.get(self.URL, {'page_size': 2})

        assert resp.status_code == 200
        assert resp.json()['count'] == 3
        assert len(resp.json()['results']) == 2

    def test_admin_can_filter_orders_by_user(self, jwt_client_factory):
        # The model role alone grants admin access: no is_staff needed.
        admin = CustomUserFactory(user_type='admin', is_staff=False)
        customer = CustomUserFactory()
        wanted = self._orders(customer)
        self._orders(admin)
        client = jwt_client_factory(admin)

        resp = client.get(self.URL, {'user': customer.id})

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [wanted.id]

    def test_legacy_staff_can_filter_orders_by_user(self, jwt_client_factory):
        staff = CustomUserFactory(user_type='customer', is_staff=True)
        customer = CustomUserFactory()
        wanted = self._orders(customer)
        client = jwt_client_factory(staff)

        resp = client.get(self.URL, {'user': customer.id})

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [wanted.id]

    def test_non_admin_user_param_is_ignored(self, jwt_client_factory):
        user = CustomUserFactory()
        other = CustomUserFactory()
        self._orders(user)
        self._orders(other)
        client = jwt_client_factory(user)

        resp = client.get(self.URL, {'user': other.id})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

class TestOrderActions:
    def test_stats_counts_only_my_orders_by_status(self, jwt_client_factory):
        user = CustomUserFactory()
        OrderFactory(user=user, status='pending')
        OrderFactory(user=user, status='pending')
        OrderFactory(user=user, status='shipped')
        OrderFactory()  # another user's order must not be counted
        client = jwt_client_factory(user)

        resp = client.get('/api/orders/orders/stats/')

        assert resp.status_code == 200
        data = resp.json()
        assert data['total'] == 3
        assert data['pending'] == 2
        assert data['shipped'] == 1
        assert data['delivered'] == 0

    def test_history_returns_only_my_orders(self, jwt_client_factory):
        user = CustomUserFactory()
        mine = OrderFactory(user=user)
        OrderFactory()
        client = jwt_client_factory(user)

        resp = client.get('/api/orders/orders/history/')

        assert resp.status_code == 200
        rows = resp.json()['results']
        assert [row['id'] for row in rows] == [mine.id]

    def test_invoice_requires_a_paid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=False)

        resp = jwt_client_factory(user).get(f'/api/orders/orders/{order.id}/invoice/')

        assert resp.status_code == 400
        assert 'unpaid' in resp.json()['error'].lower()

    def test_invoice_returns_pdf_for_a_paid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)

        resp = jwt_client_factory(user).get(f'/api/orders/orders/{order.id}/invoice/')

        assert resp.status_code == 200
        assert resp['Content-Type'] == 'application/pdf'
        assert resp.content == b'PDF content'
        assert f'invoice_{order.id}.pdf' in resp['Content-Disposition']

    def test_payment_status_reports_the_order_state(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True, payment_method='MPESA')

        resp = jwt_client_factory(user).get(
            f'/api/orders/orders/{order.id}/payment_status/'
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['payment_status'] is True
        assert data['is_paid'] is True
        assert data['payment_method'] == 'MPESA'

    def test_request_refund_creates_a_refund_for_a_delivered_paid_order(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Broken item'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert Refund.objects.filter(order=order, reason='Broken item').exists()

    def test_request_refund_requires_a_reason(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert not Refund.objects.filter(order=order).exists()

    def test_request_refund_rejected_for_an_unpaid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=False)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Broken item'},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert not Refund.objects.filter(order=order).exists()

    def test_second_request_refund_returns_the_existing_refund(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)
        client = jwt_client_factory(user)
        url = f'/api/orders/orders/{order.id}/request_refund/'

        first = client.post(
            url, {'reason': 'Broken item'}, content_type='application/json'
        )
        second = client.post(
            url, {'reason': 'Broken item again'}, content_type='application/json'
        )

        assert first.status_code == 200
        assert first.json()['created'] is True
        assert second.status_code == 200
        assert second.json()['created'] is False
        assert second.json()['refund_id'] == first.json()['refund_id']
        assert second.json()['status'] == 'Refund already open.'
        assert Refund.objects.filter(order=order).count() == 1
        assert Refund.objects.get(order=order).reason == 'Broken item'

    def test_request_refund_handles_a_lost_insert_race(
        self, jwt_client_factory, monkeypatch
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)
        winner = Refund.objects.create(order=order, reason='Winner')
        real_open = Order.open_refund_request
        stale_reads = []

        def stale_then_real(self):
            # Both pre-checks (view and model) ran before the winner
            # committed; after the failed insert the reads see it again.
            if len(stale_reads) < 2:
                stale_reads.append(self.pk)
                return None
            return real_open(self)

        monkeypatch.setattr(Order, 'open_refund_request', stale_then_real)
        monkeypatch.setattr(
            Order, 'can_request_refund', property(lambda self: True)
        )

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Loser'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['created'] is False
        assert resp.json()['refund_id'] == winner.id
        assert Refund.objects.filter(order=order).count() == 1


class TestRefundDedupeMigration:
    """0009 must reconcile duplicates without deleting Refund rows."""

    MIGRATION = 'orders.migrations.0009_refund_unique_open_per_order'

    @classmethod
    def _run(cls):
        module = importlib.import_module(cls.MIGRATION)
        module._reconcile_duplicate_open_refunds(django_apps)

    def test_keeps_every_row_and_leaves_one_open_refund_per_order(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First')
        untouched = Refund.objects.create(
            order=OrderFactory(), reason='Only one', status='approved'
        )

        # The test schema already has the new constraint (--nomigrations
        # builds it from the models), so drop its index to recreate the
        # pre-migration data. The surrounding test transaction rolls the
        # DDL back afterwards (SQLite and PostgreSQL support this).
        with connection.cursor() as cursor:
            cursor.execute('DROP INDEX unique_open_refund_per_order')
        Refund.objects.create(order=order, reason='Second')
        approved = Refund.objects.create(
            order=order, reason='Third', status='approved'
        )

        self._run()

        assert Refund.objects.filter(order=order).count() == 3
        assert Refund.objects.filter(
            order=order, status__in=('pending', 'approved')
        ).count() == 1
        keeper = Refund.objects.get(
            order=order, status__in=('pending', 'approved')
        )
        assert keeper.pk == approved.pk
        for rejected in Refund.objects.filter(order=order, status='rejected'):
            assert '[deduplicated' in rejected.reason
        untouched.refresh_from_db()
        assert untouched.status == 'approved'

    def test_migration_declares_the_partial_unique_constraint(self):
        """The data fix alone is not enough: 0009 must add the constraint.

        The suite runs with --nomigrations, so the test schema gets the index
        from the model; without this check a no-op 0009 would still pass.
        """
        module = importlib.import_module(self.MIGRATION)

        constraints = [
            operation.constraint
            for operation in module.Migration.operations
            if isinstance(operation, migrations.AddConstraint)
        ]

        assert len(constraints) == 1
        constraint = constraints[0]
        assert constraint.name == 'unique_open_refund_per_order'
        assert tuple(constraint.fields) == ('order',)
        assert constraint.condition == models.Q(
            status__in=module.OPEN_REFUND_STATUSES
        )

