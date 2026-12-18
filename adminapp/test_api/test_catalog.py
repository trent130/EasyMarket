"""API behaviour of the admin dashboard endpoints."""
from datetime import timedelta

import pytest
from django.utils import timezone

from adminapp.models import AuditLog
from orders.models import Order
from tests.factories import (
    CategoryFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
)

from .helpers import _ids, _report

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


class TestProductsAPI:
    def test_list_filters_by_search_category_and_status(self, admin_client):
        category = CategoryFactory()
        active = ProductFactory(is_active=True, category=category)
        suspended = ProductFactory(is_active=False)
        reported = ProductFactory(is_active=True)
        _report(report_type='product', object_id=str(reported.id))

        assert set(_ids(admin_client.get(f'{ADMIN}/products/', {'status': 'active'}))) == {
            active.id,
            reported.id,
        }
        assert _ids(admin_client.get(f'{ADMIN}/products/', {'status': 'suspended'})) == [suspended.id]
        assert _ids(admin_client.get(f'{ADMIN}/products/', {'status': 'reported'})) == [reported.id]
        assert _ids(admin_client.get(f'{ADMIN}/products/', {'category': category.slug})) == [active.id]
        assert _ids(admin_client.get(f'{ADMIN}/products/', {'search': active.title})) == [active.id]

    def test_remove_product_suspends_and_audits(self, admin_client):
        product = ProductFactory(is_active=True)

        resp = admin_client.post(
            f'{ADMIN}/products/{product.id}/remove/', {'reason': 'policy'}, format='json'
        )

        assert resp.status_code == 200
        product.refresh_from_db()
        assert product.is_active is False
        assert AuditLog.objects.filter(model_name='Product', object_id=str(product.id)).exists()


class TestOrdersAPI:
    def test_list_filters_by_status_payment_and_dates(self, admin_client):
        pending = OrderFactory(status='pending', payment_status=False)
        completed = OrderFactory(status='delivered', payment_status=True)
        OrderItemFactory(order=completed)
        stale = OrderFactory(status='pending', payment_status=False)
        old_date = timezone.now() - timedelta(days=10)
        Order.objects.filter(pk=stale.pk).update(created_at=old_date)

        delivered = admin_client.get(f'{ADMIN}/orders/', {'status': 'delivered'}).json()
        assert [item['id'] for item in delivered['results']] == [completed.id]
        assert delivered['results'][0]['items_count'] == 1
        assert _ids(admin_client.get(f'{ADMIN}/orders/', {'payment_status': 'completed'})) == [completed.id]
        assert set(_ids(admin_client.get(f'{ADMIN}/orders/', {'payment_status': 'pending'}))) == {
            pending.id,
            stale.id,
        }
        assert _ids(admin_client.get(f'{ADMIN}/orders/', {'payment_status': 'failed'})) == [stale.id]

        today = timezone.now().date().isoformat()
        assert set(_ids(admin_client.get(f'{ADMIN}/orders/', {'start_date': today}))) == {
            pending.id,
            completed.id,
        }
        five_days_ago = (timezone.now().date() - timedelta(days=5)).isoformat()
        assert _ids(admin_client.get(f'{ADMIN}/orders/', {'end_date': five_days_ago})) == [stale.id]
