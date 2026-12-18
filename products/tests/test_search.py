
import pytest

from tests.factories import (
    CategoryFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestProductSearchCategoryValidation:
    SEARCH = '/api/products/products/search/'

    @pytest.mark.parametrize('category', [2**31, 10**30])
    def test_out_of_range_category_returns_400(self, client, category):
        resp = client.get(self.SEARCH, {'category': category})

        assert resp.status_code == 400
        body = resp.content.decode()
        assert 'Traceback' not in body
        assert 'OverflowError' not in body

    def test_non_integer_category_returns_400(self, client):
        resp = client.get(self.SEARCH, {'category': 'not-a-number'})

        assert resp.status_code == 400

    def test_in_range_category_still_filters(self, client):
        matching = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=matching, title='Matching product')
        ProductFactory(category=other, title='Other product')

        resp = client.get(self.SEARCH, {'category': matching.id})

        assert resp.status_code == 200
        assert [item['title'] for item in resp.json()['results']] == ['Matching product']
