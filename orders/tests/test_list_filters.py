from datetime import datetime
from datetime import timezone as dt_timezone

import pytest

from orders.models import Order
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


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
