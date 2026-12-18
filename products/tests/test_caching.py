from decimal import Decimal

import pytest
from django.core.cache import cache

from products.models import Product
from tests.factories import (
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestProductCaching:
    SEARCH = '/api/products/products/search/'

    def test_anonymous_search_is_cached(self, client):
        category = CategoryFactory()
        ProductFactory(category=category)

        first = client.get(self.SEARCH, {'category': category.id})
        ProductFactory(category=category)
        second = client.get(self.SEARCH, {'category': category.id})

        assert first.status_code == 200
        assert second.status_code == 200
        assert len(second.json()['results']) == len(first.json()['results']) == 1

    def test_distinct_query_strings_do_not_share_cache_entries(self, client):
        category = CategoryFactory()
        ProductFactory(category=category, title='Headphones')
        ProductFactory(category=category, title='Charger')

        priming = client.get(self.SEARCH, {'q': ['headphones', '']})
        genuine = client.get(self.SEARCH, {'q': 'headphones'})

        assert priming.json()['count'] == 2
        assert genuine.json()['count'] == 1

    def test_authenticated_search_bypasses_the_cache(self, client, jwt_client_factory):
        category = CategoryFactory()
        ProductFactory(category=category)
        client.get(self.SEARCH, {'category': category.id})  # warm the anon entry
        ProductFactory(category=category)

        resp = jwt_client_factory(CustomUserFactory()).get(
            self.SEARCH, {'category': category.id}
        )

        assert resp.status_code == 200
        assert len(resp.json()['results']) == 2

    def test_different_filters_do_not_share_cache_entries(self, client):
        cheap = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=cheap, price=Decimal('10.00'))
        ProductFactory(category=other, price=Decimal('10.00'))

        by_category = client.get(self.SEARCH, {'category': cheap.id})
        by_price = client.get(self.SEARCH, {'max_price': '20.00'})

        assert len(by_category.json()['results']) == 1
        assert len(by_price.json()['results']) == 2

    def test_product_update_invalidates_the_detail_cache(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, title='Old title')
        detail_url = f'/api/products/products/{product.slug}/'
        assert client.get(detail_url).json()['title'] == 'Old title'

        update = jwt_client_factory(student.user).patch(
            detail_url,
            {'title': 'New title'},
            content_type='application/json',
        )
        assert update.status_code == 200

        assert client.get(detail_url).json()['title'] == 'New title'

    def test_numeric_slug_does_not_share_cache_with_numeric_id(self, client):
        target = ProductFactory(title='Legitimate target')
        impostor = ProductFactory(title='Attacker listing', slug=str(target.id))
        cache.clear()

        # Prime the slug cache for the product whose slug equals target.id.
        slug_response = client.get(f'/api/products/products/slug/{impostor.slug}/')
        assert slug_response.status_code == 200
        assert slug_response.json()['id'] == impostor.id

        # The numeric detail route must still resolve the target product by id.
        id_response = client.get(f'/api/products/products/{target.id}/')
        assert id_response.status_code == 200
        assert id_response.json()['id'] == target.id

    def test_deactivated_product_is_not_served_from_a_stale_detail_cache(self, client):
        product = ProductFactory()
        id_url = f'/api/products/products/{product.id}/'
        slug_url = f'/api/products/products/slug/{product.slug}/'
        assert client.get(id_url).status_code == 200
        assert client.get(slug_url).status_code == 200

        # Deactivate behind the view's back so no invalidation runs: only the
        # visibility re-check can refuse the stale cached payloads.
        Product.objects.filter(pk=product.pk).update(is_active=False)

        assert client.get(id_url).status_code == 404
        assert client.get(slug_url).status_code == 404
