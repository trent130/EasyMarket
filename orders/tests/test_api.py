
import pytest

from marketplace.models import CartItem
from orders.models import Order, Refund
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
    StudentFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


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
