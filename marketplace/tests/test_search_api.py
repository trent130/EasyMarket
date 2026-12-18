from decimal import Decimal

import pytest

from marketplace.models import WishList
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


class TestSearchAPI:
    def test_search_requires_auth(self, client):
        resp = client.get("/api/marketplace/search/", {"q": "test"})
        assert resp.status_code == 401

    def test_search_with_auth(self, client):
        user = CustomUserFactory()
        ProductFactory(title="Searchable Textbook")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Searchable"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_search_result_exposes_available_stock(self, client):
        user = CustomUserFactory()
        ProductFactory(title="Reserved Textbook", stock=5, reserved_stock=4)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Reserved Textbook"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        products = resp.json()['products']
        assert len(products) == 1
        assert products[0]['available_stock'] == 1

    def test_search_with_filters(self, client):
        user = CustomUserFactory()
        cat = CategoryFactory()
        ProductFactory(title="Filtered Item", price="15.00", category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Filtered", "category": cat.id, "min_price": "10", "max_price": "20", "sort_by": "price_asc"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_search_query_count_is_constant(self, client, django_assert_num_queries):
        """Search results join their seller instead of querying per product."""
        user = CustomUserFactory()
        cat = CategoryFactory()
        for i in range(30):
            ProductFactory(title=f"Item {i}", category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + products + price min + price max + category aggregation.
        with django_assert_num_queries(5):
            resp = client.get(
                "/api/marketplace/search/",
                {"q": "Item"},
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_recommendations_query_count_is_constant(
        self, client, django_assert_num_queries
    ):
        """Recommendations join their seller instead of querying per product."""
        user = CustomUserFactory()
        cat = CategoryFactory()
        product = ProductFactory(category=cat)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product)
        for _ in range(10):
            ProductFactory(category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + user's categories + recommended products.
        with django_assert_num_queries(3):
            resp = client.get(
                "/api/marketplace/recommendations/",
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_recommendations_requires_auth(self, client):
        resp = client.get("/api/marketplace/recommendations/")
        assert resp.status_code == 401

    def test_recommendations_authenticated(self, client):
        user = CustomUserFactory()
        cat = CategoryFactory()
        product = ProductFactory(category=cat)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/recommendations/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_check_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            f"/api/marketplace/wishlist/{product.slug}/check/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_by_seller(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        wishlist = WishList.objects.get(user=user)
        wishlist.products.add(product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/wishlist/by-seller/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        for entry in resp.json()["sellers"]:
            assert set(entry["seller"]) == {"id", "username"}


class TestSearchCategoryValidation:
    URL = "/api/marketplace/search/"

    @pytest.mark.parametrize('category', [2**31, 10**30])
    def test_out_of_range_category_returns_400(self, client, category):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": category},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400
        body = resp.content.decode()
        assert 'Traceback' not in body
        assert 'OverflowError' not in body

    def test_non_integer_category_returns_400(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": "not-a-number"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400

    def test_in_range_category_still_filters(self, client):
        user = CustomUserFactory()
        matching = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=matching, title='Matching product')
        ProductFactory(category=other, title='Other product')
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": matching.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 200
        assert [item['title'] for item in resp.json()['products']] == ['Matching product']


class TestTextbookSearchOrdering:
    """The textbooks dashboard sends sortBy; the contract also allows ordering."""

    URL = '/api/marketplace/textbooks/search/'

    def _textbook(self, **kwargs):
        return ProductFactory(isbn='9780000000099', is_active=True, is_draft=False, **kwargs)

    def _titles(self, response):
        return [row['title'] for row in response.json()['results']]

    def test_ordering_param_sorts_by_price(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'ordering': 'price'})

        assert resp.status_code == 200
        assert self._titles(resp) == ['Cheap', 'Expensive']

    def test_ordering_param_desc(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'ordering': '-price'})

        assert self._titles(resp) == ['Expensive', 'Cheap']

    def test_sort_by_frontend_values_are_mapped(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        low = client.get(self.URL, {'sortBy': 'price-low'})
        high = client.get(self.URL, {'sortBy': 'price-high'})

        assert self._titles(low) == ['Cheap', 'Expensive']
        assert self._titles(high) == ['Expensive', 'Cheap']

    def test_explicit_ordering_wins_over_sort_by(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'sortBy': 'price-low', 'ordering': '-price'})

        assert self._titles(resp) == ['Expensive', 'Cheap']

    def test_invalid_ordering_is_safe(self, client):
        self._textbook(title='One')

        resp = client.get(self.URL, {'ordering': 'student__password'})

        assert resp.status_code == 200
        assert self._titles(resp) == ['One']
