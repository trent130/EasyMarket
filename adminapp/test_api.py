"""API behaviour of the admin dashboard endpoints."""
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from adminapp.models import AuditLog, Report, SystemSettings, VerificationRequest
from orders.models import Order
from tests.factories import (
    CategoryFactory,
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


@pytest.fixture(autouse=True)
def _media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    settings.SECURE_SSL_REDIRECT = False
    return tmp_path


@pytest.fixture
def admin_user():
    return CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')


@pytest.fixture
def admin_client(jwt_client_factory, admin_user):
    return jwt_client_factory(admin_user)


def _verification(user=None, **kwargs):
    return VerificationRequest.objects.create(
        user=user or CustomUserFactory(),
        document_type='student_id',
        document_file=SimpleUploadedFile('doc.pdf', b'%PDF-1.4'),
        **kwargs,
    )


def _report(**kwargs):
    defaults = {
        'reporter': CustomUserFactory(),
        'report_type': 'product',
        'object_id': '1',
        'reason': 'spam',
    }
    defaults.update(kwargs)
    return Report.objects.create(**defaults)


def _ids(response):
    return [item['id'] for item in response.json()['results']]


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


class TestUsersAPI:
    def test_list_supports_search_type_active_and_pagination(self, admin_client):
        CustomUserFactory(username='alice', email='alice@example.com', user_type='student')
        CustomUserFactory(
            username='bob', email='bob@example.com', user_type='customer', is_active=False
        )

        assert admin_client.get(f'{ADMIN}/users/', {'search': 'alice'}).json()['total'] == 1
        assert admin_client.get(f'{ADMIN}/users/', {'search': 'example.com'}).json()['total'] >= 2
        assert admin_client.get(f'{ADMIN}/users/', {'user_type': 'customer'}).json()['total'] == 1
        assert admin_client.get(f'{ADMIN}/users/', {'is_active': 'false'}).json()['total'] == 1

        page = admin_client.get(f'{ADMIN}/users/', {'page_size': 1, 'page': 2}).json()
        assert page['page'] == 2
        assert len(page['results']) == 1
        assert page['total_pages'] > 2

    def test_update_status_activates_deactivates_and_rejects_unknown(self, admin_client):
        target = CustomUserFactory()

        resp = admin_client.put(
            f'{ADMIN}/users/{target.id}/status/', {'status': 'inactive'}, format='json'
        )
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_active is False
        assert AuditLog.objects.filter(model_name='CustomUser', object_id=str(target.id)).exists()

        resp = admin_client.put(
            f'{ADMIN}/users/{target.id}/status/', {'status': 'bogus'}, format='json'
        )
        assert resp.status_code == 400

    def test_suspend_and_activate(self, admin_client):
        target = CustomUserFactory()

        resp = admin_client.post(
            f'{ADMIN}/users/{target.id}/suspend/', {'reason': 'abuse'}, format='json'
        )
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_active is False

        resp = admin_client.post(f'{ADMIN}/users/{target.id}/activate/', {}, format='json')
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_active is True

        assert AuditLog.objects.filter(action='suspend').exists()
        assert AuditLog.objects.filter(action='activate').exists()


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


class TestVerificationsAPI:
    def test_list_filters_by_status(self, admin_client):
        pending = _verification()
        _verification(status='approved')

        resp = admin_client.get(f'{ADMIN}/verifications/', {'status': 'pending'})

        assert _ids(resp) == [pending.id]
        assert resp.json()['results'][0]['document_file'].endswith(
            f'/api/admin/verifications/{pending.id}/document/'
        )

    def test_handle_approves_and_rejects(self, admin_client, admin_user):
        first = _verification()
        resp = admin_client.post(
            f'{ADMIN}/verifications/{first.id}/approve/', {'reason': 'ok'}, format='json'
        )
        assert resp.status_code == 200
        first.refresh_from_db()
        assert first.status == 'approved'
        assert first.admin_notes == 'ok'
        assert first.reviewed_by == admin_user
        assert first.reviewed_at is not None

        second = _verification()
        resp = admin_client.post(
            f'{ADMIN}/verifications/{second.id}/reject/', {'reason': 'blurry'}, format='json'
        )
        second.refresh_from_db()
        assert second.status == 'rejected'

    def test_unknown_action_is_rejected(self, admin_client):
        request_obj = _verification()

        resp = admin_client.post(
            f'{ADMIN}/verifications/{request_obj.id}/bogus/', {}, format='json'
        )

        assert resp.status_code == 400
        request_obj.refresh_from_db()
        assert request_obj.status == 'pending'


class TestReportsAPI:
    def test_list_filters_by_type_and_status(self, admin_client):
        product_report = _report(report_type='product')
        user_report = _report(report_type='user', status='resolved')

        assert _ids(admin_client.get(f'{ADMIN}/reports/', {'type': 'product'})) == [product_report.id]
        assert _ids(admin_client.get(f'{ADMIN}/reports/', {'status': 'resolved'})) == [user_report.id]

    def test_handle_resolves_and_dismisses(self, admin_client, admin_user):
        report = _report()
        resp = admin_client.post(
            f'{ADMIN}/reports/{report.id}/resolve/', {'notes': 'handled'}, format='json'
        )
        assert resp.status_code == 200
        report.refresh_from_db()
        assert report.status == 'resolved'
        assert report.admin_notes == 'handled'
        assert report.handled_by == admin_user
        assert report.resolved_at is not None

        other = _report()
        admin_client.post(f'{ADMIN}/reports/{other.id}/dismiss/', {}, format='json')
        other.refresh_from_db()
        assert other.status == 'dismissed'

    def test_unknown_action_is_rejected(self, admin_client):
        report = _report()

        resp = admin_client.post(f'{ADMIN}/reports/{report.id}/bogus/', {}, format='json')

        assert resp.status_code == 400
        report.refresh_from_db()
        assert report.status == 'pending'


class TestSystemSettingsAPI:
    def test_get_creates_the_singleton_and_put_updates_it(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/settings/')
        assert resp.status_code == 200
        assert SystemSettings.objects.count() == 1

        resp = admin_client.put(
            f'{ADMIN}/settings/', {'site_name': 'Renamed', 'max_file_size': 1024}, format='json'
        )
        assert resp.status_code == 200
        assert resp.json()['site_name'] == 'Renamed'
        assert SystemSettings.objects.get().max_file_size == 1024

    def test_invalid_update_is_400(self, admin_client):
        resp = admin_client.put(f'{ADMIN}/settings/', {'max_file_size': 'lots'}, format='json')

        assert resp.status_code == 400
        assert 'max_file_size' in resp.json()


class TestAuditLogsAPI:
    def test_list_filters_by_user_action_and_dates(self, admin_client, admin_user):
        AuditLog.objects.create(user=admin_user, action='update', model_name='X', object_id='1')
        AuditLog.objects.create(user=admin_user, action='delete', model_name='Y', object_id='2')

        assert admin_client.get(f'{ADMIN}/audit-logs/', {'action': 'delete'}).json()['total'] == 1
        assert admin_client.get(f'{ADMIN}/audit-logs/', {'user_id': admin_user.id}).json()['total'] == 2
        assert admin_client.get(
            f'{ADMIN}/audit-logs/', {'start_date': '2000-01-01', 'end_date': '2999-01-01'}
        ).json()['total'] == 2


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

        assert resp.status_code == 500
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


class TestSystemAPI:
    def test_system_health_reports_each_section(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/system/health/')

        assert resp.status_code == 200
        body = resp.json()
        assert body['database_status'] == 'healthy'
        assert 'total' in body['storage_usage']
        assert 'total' in body['memory_usage']
        assert body['active_users'] == 0

    def test_backup_and_restore_are_audited(self, admin_client):
        resp = admin_client.post(f'{ADMIN}/system/backup/', {}, format='json')
        assert resp.status_code == 200
        backup_id = resp.json()['backup_id']

        resp = admin_client.post(f'{ADMIN}/system/restore/{backup_id}/', {}, format='json')

        assert resp.status_code == 200
        assert AuditLog.objects.filter(object_id=backup_id).count() == 2


class TestUsersListFilteringAndSorting:
    """Query params the customers dashboard sends: status/sort_by/sort_order."""

    URL = f'{ADMIN}/users/'

    def _users(self):
        return {
            'active': CustomUserFactory(username='zoe', email='zoe@example.com'),
            'suspended': CustomUserFactory(
                username='amy', email='amy@example.com', is_active=False
            ),
        }

    def test_status_alias_maps_to_is_active(self, admin_client):
        users = self._users()

        active = admin_client.get(self.URL, {'status': 'active'}).json()
        suspended = admin_client.get(self.URL, {'status': 'suspended'}).json()
        inactive = admin_client.get(self.URL, {'status': 'inactive'}).json()

        assert all(row['is_active'] for row in active['results'])
        assert str(users['suspended'].id) not in {row['id'] for row in active['results']}
        assert str(users['suspended'].id) in {row['id'] for row in suspended['results']}
        assert all(not row['is_active'] for row in suspended['results'])
        assert {row['id'] for row in suspended['results']} == {
            row['id'] for row in inactive['results']
        }

    def test_sort_by_and_order(self, admin_client):
        self._users()

        ascending = admin_client.get(
            self.URL, {'sort_by': 'username', 'sort_order': 'asc'}
        )
        descending = admin_client.get(
            self.URL, {'sort_by': 'username', 'sort_order': 'desc'}
        )

        assert ascending.status_code == 200
        names = [row['username'] for row in ascending.json()['results']]
        assert names == sorted(names)
        assert [row['username'] for row in descending.json()['results']] == sorted(
            names, reverse=True
        )

    def test_whitelisted_aliases_sort(self, admin_client):
        self._users()

        by_email = admin_client.get(self.URL, {'sort_by': 'email', 'sort_order': 'asc'})
        by_joined = admin_client.get(
            self.URL, {'sort_by': 'date_joined', 'sort_order': 'desc'}
        )

        assert by_email.status_code == 200
        emails = [row['email'] for row in by_email.json()['results']]
        assert emails == sorted(emails)
        assert by_joined.status_code == 200

    def test_unknown_sort_field_is_ignored(self, admin_client):
        self._users()

        resp = admin_client.get(
            self.URL, {'sort_by': 'password', 'sort_order': 'asc'}
        )

        assert resp.status_code == 200
        assert resp.json()['total'] >= 2

    def test_invalid_pagination_values_do_not_error(self, admin_client):
        self._users()

        resp = admin_client.get(self.URL, {'page': 'abc', 'page_size': 'xyz'})

        assert resp.status_code == 200
        assert resp.json()['page'] == 1
