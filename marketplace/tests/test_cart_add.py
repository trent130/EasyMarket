
import pytest

from marketplace.models import CartItem
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


class TestCartAddItem:
    def _url(self, cart):
        return f'/api/marketplace/cart/{cart.id}/add/'

    def test_merges_a_duplicate_product_into_one_row(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=10)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['action'] == 'updated'
        assert CartItem.objects.filter(cart=cart, product=product).count() == 1
        assert CartItem.objects.get(cart=cart, product=product).quantity == 3

    def test_rejects_a_new_item_above_available_stock(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=3, reserved_stock=1)  # 2 available

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 3},
            content_type='application/json',
        )

        assert resp.status_code == 400
        data = resp.json()
        assert data['code'] == 'insufficient_stock'
        assert data['available_stock'] == 2
        assert not CartItem.objects.filter(cart=cart, product=product).exists()

    def test_merge_counts_the_existing_quantity_against_stock(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=3)
        CartItemFactory(cart=cart, product=product, quantity=2)

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 400
        data = resp.json()
        assert data['code'] == 'insufficient_stock'
        assert data['current_quantity'] == 2
        assert data['requested_quantity'] == 2
        assert CartItem.objects.get(cart=cart, product=product).quantity == 2

    def test_requires_a_product(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            self._url(cart), {}, content_type='application/json'
        )

        assert resp.status_code == 400
        assert 'product' in resp.json()['error']

    def test_unknown_or_inactive_product_is_404(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        inactive = ProductFactory(is_active=False)

        unknown = jwt_client_factory(user).post(
            self._url(cart),
            {'product': 999999, 'quantity': 1},
            content_type='application/json',
        )
        hidden = jwt_client_factory(user).post(
            self._url(cart),
            {'product': inactive.id, 'quantity': 1},
            content_type='application/json',
        )

        assert unknown.status_code == 404
        assert hidden.status_code == 404

    def test_rejects_non_positive_and_non_numeric_quantity(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=10)
        client = jwt_client_factory(user)

        zero = client.post(
            self._url(cart),
            {'product': product.id, 'quantity': 0},
            content_type='application/json',
        )
        garbage = client.post(
            self._url(cart),
            {'product': product.id, 'quantity': 'many'},
            content_type='application/json',
        )

        assert zero.status_code == 400
        assert garbage.status_code == 400

    def test_cannot_add_to_another_users_cart(self, jwt_client_factory):
        owner = CustomUserFactory()
        cart = CartFactory(user=owner)
        product = ProductFactory(stock=10)
        intruder = CustomUserFactory()

        resp = jwt_client_factory(intruder).post(
            self._url(cart),
            {'product': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 404
        assert not CartItem.objects.filter(cart=cart).exists()


class TestCartAddInvalidProductId:
    """A malformed product_id is a 400, not a 500."""

    @pytest.mark.parametrize('product_id', ['1 OR 1=1', [1]])
    def test_malformed_product_id_returns_400(self, jwt_client_factory, product_id):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product_id, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 400


class TestCartMalformedPayloads:
    """Malformed ids and quantities are 400s, never 500s."""

    @pytest.mark.parametrize('quantity', [[1], {'a': 1}])
    def test_add_with_malformed_quantity_returns_400(
        self, jwt_client_factory, quantity
    ):
        user = CustomUserFactory()
        product = ProductFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': quantity},
            format='json',
        )

        assert resp.status_code == 400

    @pytest.mark.parametrize('product', [[1], {'a': 1}])
    def test_add_item_with_malformed_product_returns_400(
        self, jwt_client_factory, product
    ):
        user = CustomUserFactory()
        cart = CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 400

    def test_add_item_with_malformed_quantity_returns_400(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=5)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product.id, 'quantity': [1]},
            format='json',
        )

        assert resp.status_code == 400

    @pytest.mark.parametrize('product_id', ['abc', [1]])
    def test_update_quantity_with_malformed_product_returns_400(
        self, jwt_client_factory, product_id
    ):
        user = CustomUserFactory()
        CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product_id, 'quantity': 2},
            format='json',
        )

        assert resp.status_code == 400

    def test_update_quantity_with_malformed_quantity_returns_400(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        product = ProductFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product.id, 'quantity': [1]},
            format='json',
        )

        assert resp.status_code == 400
