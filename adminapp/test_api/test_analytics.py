"""API behaviour of the admin dashboard endpoints."""
from datetime import timedelta

import pytest
from django.utils import timezone

from orders.models import Order
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


class TestAnalyticsAPI:
    @pytest.mark.parametrize('metric', ['users', 'orders', 'revenue'])
    def test_analytics_data_for_each_metric(self, admin_client, metric):
        OrderFactory(payment_status=True, total_amount=20)

        resp = admin_client.get(f'{ADMIN}/analytics/', {'metric': metric, 'period': 'day'})

        assert resp.status_code == 200
        body = resp.json()
        assert body['metric'] == metric
        assert len(body['data']) == 30

    def test_analytics_data_week_period_and_start_date(self, admin_client):
        resp = admin_client.get(
            f'{ADMIN}/analytics/', {'metric': 'users', 'period': 'week', 'start_date': '2020-01-01'}
        )

        assert resp.status_code == 200
        assert len(resp.json()['data']) == 12

    def test_analytics_data_invalid_start_date_returns_error(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/analytics/', {'metric': 'users', 'start_date': 'nope'})

        assert resp.status_code == 400
        assert 'error' in resp.json()

    @pytest.mark.parametrize('period', ['week', 'month', 'year'])
    def test_analytics_dashboard_for_each_period(self, admin_client, period):
        order = OrderFactory(payment_status=True, total_amount=10)
        OrderItemFactory(order=order, product=ProductFactory())

        resp = admin_client.get(f'{ADMIN}/analytics/dashboard/', {'period': period})

        assert resp.status_code == 200
        body = resp.json()
        assert body['sales_data']
        assert body['customer_data']
        assert body['category_data']
        assert body['metrics']['average_order_value'] > 0

    def test_analytics_dashboard_does_not_fabricate_cost_and_value(self, admin_client):
        payer = CustomUserFactory()
        OrderFactory(user=payer, payment_status=True, total_amount=30)
        OrderFactory(user=payer, payment_status=True, total_amount=30)
        old = OrderFactory(user=payer, payment_status=True, total_amount=60)
        Order.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=60)
        )
        # Guest orders must not inflate the numerator: there is no customer
        # to put in the denominator.
        OrderFactory(user=None, payment_status=True, total_amount=100)

        metrics = admin_client.get(f'{ADMIN}/analytics/dashboard/').json()['metrics']

        # No marketing spend is tracked, so acquisition cost is unknown, not 0.
        assert metrics['customer_acquisition_cost'] is None
        assert metrics['cac_change'] is None
        # All-time paid revenue per paying customer: (30 + 30 + 60) / 1.
        assert metrics['customer_lifetime_value'] == 120.0
        # Prior average was 60, so this period moved it by +100%.
        assert metrics['clv_change'] == 100.0
        # It is not a multiple of AOV (30), as the old fabricated value was.
        assert metrics['customer_lifetime_value'] != metrics['average_order_value'] * 3

    def test_analytics_dashboard_does_not_fabricate_profit(self, admin_client):
        order = OrderFactory(payment_status=True, total_amount=100)
        OrderItemFactory(order=order, product=ProductFactory())

        body = admin_client.get(f'{ADMIN}/analytics/dashboard/').json()

        assert body['sales_data']
        # No cost data is recorded, so profit is unknown (null), not a
        # revenue-times-margin invention.
        assert all(entry['profit'] is None for entry in body['sales_data'])

    def test_analytics_dashboard_empty_metrics_are_honest(self, admin_client):
        metrics = admin_client.get(f'{ADMIN}/analytics/dashboard/').json()['metrics']

        assert metrics['customer_acquisition_cost'] is None
        assert metrics['customer_lifetime_value'] == 0
        # No baseline to compare against: unknown, not a fake 0%.
        assert metrics['clv_change'] is None
        assert metrics['aov_change'] is None
