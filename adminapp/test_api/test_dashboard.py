"""API behaviour of the admin dashboard endpoints."""
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    ProductFactory,
)
from users.models import UserSession

from .helpers import _report, _verification

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


def test_non_staff_user_is_forbidden(jwt_client_factory):
    client = jwt_client_factory(CustomUserFactory())

    for path in ('dashboard/', 'users/', 'products/', 'orders/', 'reports/', 'settings/'):
        assert client.get(f'{ADMIN}/{path}').status_code == 403


class TestDashboardAPI:
    def test_dashboard_aggregates_counts_and_charts(self, admin_client):
        ProductFactory()
        OrderFactory(payment_status=True, total_amount=50)
        OrderFactory(payment_status=False)
        _verification()
        _report()

        resp = admin_client.get(f'{ADMIN}/dashboard/')

        assert resp.status_code == 200
        body = resp.json()
        assert body['total_products'] == 1
        assert body['total_orders'] == 2
        assert float(body['total_revenue']) == 50.0
        assert body['pending_verifications'] == 1
        assert body['pending_reports'] == 1
        assert len(body['revenue_chart']) == 30
        assert len(body['user_growth_chart']) == 30
        assert len(body['recent_users']) <= 5

    def test_dashboard_is_empty_safe(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/dashboard/')

        assert resp.status_code == 200
        assert float(resp.json()['total_revenue']) == 0.0

    def test_dashboard_counts_come_from_full_tables_not_capped_lists(self, admin_client):
        for _ in range(6):
            OrderFactory(status='pending')
        OrderFactory(status='delivered')
        ProductFactory()
        ProductFactory()
        ProductFactory()

        body = admin_client.get(f'{ADMIN}/dashboard/').json()

        # Six pending orders but the recent list is capped at five: the count
        # must not be derived from that list.
        assert body['pending_orders'] == 6
        assert len(body['recent_orders']) <= 5
        assert body['total_products'] == 3

    def test_dashboard_active_users_counts_recent_active_sessions(self, admin_client):
        recent = CustomUserFactory()
        stale = CustomUserFactory()
        disabled = CustomUserFactory()
        deactivated = CustomUserFactory(is_active=False)
        UserSession.objects.create(user=recent, jti='a' * 36)
        UserSession.objects.create(user=recent, jti='b' * 36)
        stale_session = UserSession.objects.create(user=stale, jti='c' * 36)
        UserSession.objects.filter(pk=stale_session.pk).update(
            last_active=timezone.now() - timedelta(days=40)
        )
        UserSession.objects.create(user=disabled, jti='d' * 36, is_active=False)
        UserSession.objects.create(user=deactivated, jti='e' * 36)

        body = admin_client.get(f'{ADMIN}/dashboard/').json()

        # Two sessions for one user still count once; stale and inactive
        # sessions and deactivated accounts are excluded.
        assert body['active_users'] == 1

    def test_dashboard_recent_orders_embed_user_object(self, admin_client):
        order = OrderFactory()

        recent = admin_client.get(f'{ADMIN}/dashboard/').json()['recent_orders']

        assert recent[0]['id'] == order.id
        assert recent[0]['user'] == {
            'id': str(order.user.id),
            'username': order.user.username,
            'email': order.user.email,
        }
