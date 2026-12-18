
import pytest

from tests.factories import (
    CartFactory,
    CartItemFactory,
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
)

from .helpers import (
    _auth,
)

pytestmark = pytest.mark.django_db


class TestSearchVisibilityAndValidation:
    def test_search_hides_inactive_and_draft_products(self, client):
        user = CustomUserFactory()
        ProductFactory(title='Widget Visible')
        ProductFactory(title='Widget Inactive', is_active=False)
        ProductFactory(title='Widget Draft', is_draft=True)

        resp = client.get(
            '/api/marketplace/search/', {'q': 'Widget'}, **_auth(user)
        )
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()['products']]
        assert titles == ['Widget Visible']

    def test_invalid_category_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'category': 'not-an-id'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_invalid_min_price_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'min_price': 'abc'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_invalid_max_price_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'max_price': 'abc'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_valid_category_filter(self, client):
        user = CustomUserFactory()
        category = CategoryFactory()
        ProductFactory(title='In category', category=category)

        resp = client.get(
            '/api/marketplace/search/',
            {'category': str(category.id)},
            **_auth(user),
        )
        assert resp.status_code == 200
        assert [p['title'] for p in resp.json()['products']] == ['In category']


class TestRelatedProductsVisibility:
    def test_related_products_hide_inactive_and_draft(self, client):
        category = CategoryFactory()
        target = ProductFactory(category=category, title='Target')
        ProductFactory(category=category, title='Visible related')
        ProductFactory(category=category, title='Draft related', is_draft=True)
        ProductFactory(category=category, title='Inactive related', is_active=False)

        resp = client.get(f'/api/products/products/{target.slug}/')
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()['related_products']]
        assert 'Visible related' in titles
        assert 'Draft related' not in titles
        assert 'Inactive related' not in titles


class TestSearchNonFinitePrices:
    @pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity'])
    def test_min_price_must_be_finite(self, client, value):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'min_price': value}, **_auth(user)
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity'])
    def test_max_price_must_be_finite(self, client, value):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'max_price': value}, **_auth(user)
        )
        assert resp.status_code == 400


class TestRecommendationsVisibility:
    def test_recommendations_hide_inactive_and_draft(self, client):
        user = CustomUserFactory()
        category = CategoryFactory()
        purchased = ProductFactory(category=category)
        CartItemFactory(cart=CartFactory(user=user), product=purchased)
        ProductFactory(category=category, title='Visible recommendation')
        ProductFactory(category=category, title='Draft recommendation', is_draft=True)
        ProductFactory(category=category, title='Inactive recommendation', is_active=False)

        resp = client.get('/api/marketplace/recommendations/', **_auth(user))
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()]
        assert 'Visible recommendation' in titles
        assert 'Draft recommendation' not in titles
        assert 'Inactive recommendation' not in titles
