
import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse

from marketplace.models import CartItem
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    ProductFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db


class TestCartAPI:
    def test_add_to_cart(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["action"] == "created"

    def test_add_to_cart_no_auth(self, client):
        resp = client.post("/api/marketplace/cart/add/", {"product_id": 1})
        assert resp.status_code == 401

    def test_add_to_cart_missing_product_id(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/", {},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        assert "product_id" in resp.json()["error"]

    def test_add_to_cart_invalid_quantity(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": -1},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_add_to_cart_insufficient_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 999},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_cart_list(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=3)
        resp = client.get(
            "/api/marketplace/cart/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_cart_list_query_count_is_constant(self, client, django_assert_num_queries):
        """Cart items join their product's seller instead of querying per item."""
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        for _ in range(10):
            CartItemFactory(cart=cart, product=ProductFactory())
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + cart + prefetched items (product and seller joined).
        with django_assert_num_queries(3):
            resp = client.get(
                "/api/marketplace/cart/",
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_cart_remove_item(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/cart/{cart.id}/remove_item/",
            {"item_id": item.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_cart_clear(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=2)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/cart/{cart.id}/clear/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_cart_update_quantity(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 5},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_cart_update_quantity_url_by_name_reaches_action(self, client):
        """The hyphenated route must not be swallowed by the router detail route."""
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        url = reverse('cart-update-quantity')
        assert url == '/api/marketplace/cart/update-quantity/'

        resp = client.post(
            url,
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert resp.json()['new_quantity'] == 2

    def test_add_to_cart_counts_reserved_stock_as_unavailable(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, reserved_stock=4)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'insufficient_stock'
        assert body['available_stock'] == 1
        assert body['current_quantity'] == 0
        assert body['requested_quantity'] == 2

        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 1},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201

    def test_update_quantity_counts_reserved_stock_as_unavailable(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, reserved_stock=4)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'insufficient_stock'
        assert body['available_stock'] == 1
        assert body['current_quantity'] == 1
        assert body['requested_quantity'] == 2


class TestCartSelfPurchase:
    """A seller must never be able to buy their own listing."""

    def _own_product(self, user, **kwargs):
        return ProductFactory(student=StudentFactory(user=user), **kwargs)

    def test_add_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        product = self._own_product(user)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'own_listing'
        assert body['error'] == 'You cannot buy your own listing.'
        assert not CartItem.objects.filter(cart__user=user, product=product).exists()

    def test_add_item_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = self._own_product(user)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert resp.json()['code'] == 'own_listing'
        assert not CartItem.objects.filter(cart=cart, product=product).exists()

    def test_update_quantity_of_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = self._own_product(user)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert resp.json()['code'] == 'own_listing'
        assert CartItem.objects.get(cart=cart, product=product).quantity == 1

    def test_another_users_listing_is_still_accepted(self, jwt_client_factory):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 201
        assert CartItem.objects.filter(cart__user=user, product=product).exists()


class TestCartIntegrity:
    def _token(self, user):
        from rest_framework_simplejwt.tokens import AccessToken
        return f"Bearer {AccessToken.for_user(user)}"

    def test_adding_same_product_twice_keeps_one_line(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        auth = self._token(user)

        first = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=auth,
        )
        second = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 1},
            HTTP_AUTHORIZATION=auth,
        )

        assert first.status_code == 201
        assert second.status_code == 200
        assert second.json()['action'] == 'updated'
        items = CartItem.objects.filter(cart__user=user, product=product)
        assert items.count() == 1
        assert items.get().quantity == 3

    def test_duplicate_cart_line_is_rejected_by_constraint(self):
        cart = CartFactory()
        product = ProductFactory()
        CartItemFactory(cart=cart, product=product)

        with pytest.raises(IntegrityError), transaction.atomic():
            CartItemFactory(cart=cart, product=product)

    def test_update_quantity_persists_new_value(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart, product=product, quantity=1)

        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 3},
            HTTP_AUTHORIZATION=self._token(user),
        )

        assert resp.status_code == 200
        item.refresh_from_db()
        assert item.quantity == 3
