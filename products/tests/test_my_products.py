
import pytest

from tests.factories import (
    CategoryFactory,
    ProductFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestMyProductsFilters:
    """Query params the seller dashboard sends to my-products."""

    URL = '/api/products/products/my-products/'

    def _seller(self, jwt_client_factory):
        student = StudentFactory()
        return student, jwt_client_factory(student.user)

    def _ids(self, response):
        return {row['id'] for row in response.json()['results']}

    def test_status_filters_are_disjoint(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        active = ProductFactory(student=student, is_active=True, is_draft=False, stock=5)
        draft = ProductFactory(student=student, is_draft=True)
        sold = ProductFactory(student=student, is_draft=False, stock=0)

        active_ids = self._ids(client.get(self.URL, {'status': 'active'}))
        draft_ids = self._ids(client.get(self.URL, {'status': 'draft'}))
        sold_ids = self._ids(client.get(self.URL, {'status': 'sold'}))
        all_ids = self._ids(client.get(self.URL, {'status': 'all'}))

        assert active_ids == {active.id}
        assert draft_ids == {draft.id}
        assert sold_ids == {sold.id}
        assert all_ids == {active.id, draft.id, sold.id}

    def test_status_only_returns_own_products(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)
        ProductFactory()

        resp = client.get(self.URL, {'status': 'active'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

    def test_invalid_status_is_ignored(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)

        resp = client.get(self.URL, {'status': 'bogus'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

    def test_is_draft_still_works(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        draft = ProductFactory(student=student, is_draft=True)
        ProductFactory(student=student, is_draft=False)

        resp = client.get(self.URL, {'is_draft': 'true'})

        assert resp.status_code == 200
        assert self._ids(resp) == {draft.id}

    def test_search_narrows_by_title(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        matching = ProductFactory(student=student, title='Linear Algebra Notes')
        ProductFactory(student=student, title='Physics Handbook')

        resp = client.get(self.URL, {'search': 'Linear Algebra'})

        assert resp.status_code == 200
        assert self._ids(resp) == {matching.id}

    def test_category_filters_by_slug_and_id(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        category = CategoryFactory()
        matching = ProductFactory(student=student, category=category)
        ProductFactory(student=student)

        by_slug = client.get(self.URL, {'category': category.slug})
        by_id = client.get(self.URL, {'category': str(category.id)})

        assert self._ids(by_slug) == {matching.id}
        assert self._ids(by_id) == {matching.id}

    def test_page_size_and_limit_control_page_length(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        for _ in range(3):
            ProductFactory(student=student)

        by_page_size = client.get(self.URL, {'page_size': 2})
        by_limit = client.get(self.URL, {'limit': 1})

        assert len(by_page_size.json()['results']) == 2
        assert len(by_limit.json()['results']) == 1

    def test_invalid_page_size_falls_back_to_default(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)

        resp = client.get(self.URL, {'page_size': 'nope', 'limit': '-4'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1
