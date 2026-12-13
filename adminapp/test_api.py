"""API behaviour of the admin dashboard endpoints."""
import json
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.auth.hashers import check_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from adminapp.models import AuditLog, Report, SystemSettings, VerificationRequest
from orders.models import Order
from products.models import Product
from tests.factories import (
    CategoryFactory,
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
)
from users.models import CustomUser, Student, UserSession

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

    def test_create_requires_admin(self, jwt_client_factory):
        client = jwt_client_factory(CustomUserFactory())

        resp = client.post(
            f'{ADMIN}/users/',
            {'username': 'new', 'email': 'new@example.com', 'password': 'StrongPass1!'},
            format='json',
        )

        assert resp.status_code == 403

    def test_create_user_hashes_password_and_returns_contract_fields(self, admin_client):
        resp = admin_client.post(f'{ADMIN}/users/', {
            'username': 'newuser',
            'email': 'newuser@example.com',
            'password': 'StrongPass1!',
            'first_name': 'New',
            'last_name': 'User',
            'user_type': 'customer',
        }, format='json')

        assert resp.status_code == 201
        body = resp.json()
        assert set(body) == {
            'id', 'username', 'email', 'first_name', 'last_name',
            'user_type', 'is_active', 'date_joined',
        }
        created = CustomUser.objects.get(id=body['id'])
        assert check_password('StrongPass1!', created.password)
        assert created.user_type == 'customer'
        assert created.first_name == 'New'
        assert AuditLog.objects.filter(
            action='create', model_name='CustomUser', object_id=str(created.id)
        ).exists()

    def test_create_admin_grants_staff_access(self, admin_client, jwt_client_factory):
        resp = admin_client.post(f'{ADMIN}/users/', {
            'username': 'newadmin',
            'email': 'newadmin@example.com',
            'password': 'StrongPass1!',
            'user_type': 'admin',
        }, format='json')

        assert resp.status_code == 201
        created = CustomUser.objects.get(id=resp.json()['id'])
        assert created.is_staff is True
        assert created.is_superuser is False
        assert jwt_client_factory(created).get(f'{ADMIN}/users/').status_code == 200

    def test_role_changes_keep_staff_access_in_sync(self, admin_client, jwt_client_factory):
        target = CustomUserFactory(user_type='customer', is_staff=False)
        assert jwt_client_factory(target).get(f'{ADMIN}/users/').status_code == 403

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'admin'}, format='json'
        )
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_staff is True
        assert jwt_client_factory(target).get(f'{ADMIN}/users/').status_code == 200

        CustomUser.objects.filter(pk=target.pk).update(is_superuser=True)
        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'customer'}, format='json'
        )
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_staff is False
        assert target.is_superuser is False
        assert jwt_client_factory(target).get(f'{ADMIN}/users/').status_code == 403

    def test_demotion_revokes_access_from_createsuperuser_account(
        self, admin_client, jwt_client_factory
    ):
        # createsuperuser leaves user_type at the model default: a staff
        # superuser whose user_type is not 'admin'.
        superuser = CustomUserFactory(
            user_type='student', is_staff=True, is_superuser=True
        )
        assert jwt_client_factory(superuser).get(f'{ADMIN}/users/').status_code == 200

        resp = admin_client.patch(
            f'{ADMIN}/users/{superuser.id}/', {'user_type': 'customer'}, format='json'
        )

        assert resp.status_code == 200
        superuser.refresh_from_db()
        assert superuser.user_type == 'customer'
        assert superuser.is_staff is False
        assert superuser.is_superuser is False
        assert jwt_client_factory(superuser).get(f'{ADMIN}/users/').status_code == 403

    def test_create_requires_user_type_and_defaults_blank_names(self, admin_client):
        missing = admin_client.post(f'{ADMIN}/users/', {
            'username': 'noRole',
            'email': 'noRole@example.com',
            'password': 'StrongPass1!',
        }, format='json')
        assert missing.status_code == 400
        assert 'user_type' in missing.json()
        assert not CustomUser.objects.filter(username='noRole').exists()

        resp = admin_client.post(f'{ADMIN}/users/', {
            'username': 'defaulted',
            'email': 'defaulted@example.com',
            'password': 'StrongPass1!',
            'user_type': 'student',
        }, format='json')

        assert resp.status_code == 201
        assert resp.json()['user_type'] == 'student'
        assert resp.json()['first_name'] == ''
        assert resp.json()['last_name'] == ''

    def test_create_rejects_duplicate_username_and_email(self, admin_client):
        CustomUserFactory(username='taken', email='taken@example.com')
        base = {'password': 'StrongPass1!'}

        same_username = admin_client.post(
            f'{ADMIN}/users/',
            {**base, 'username': 'TAKEN', 'email': 'other@example.com'},
            format='json',
        )
        assert same_username.status_code == 400
        assert 'username' in same_username.json()

        same_email = admin_client.post(
            f'{ADMIN}/users/',
            {**base, 'username': 'other', 'email': 'TAKEN@example.com'},
            format='json',
        )
        assert same_email.status_code == 400
        assert 'email' in same_email.json()

    def test_create_rejects_weak_password_and_unknown_role(self, admin_client):
        weak = admin_client.post(f'{ADMIN}/users/', {
            'username': 'weak', 'email': 'weak@example.com', 'password': '123',
            'user_type': 'customer',
        }, format='json')
        assert weak.status_code == 400
        assert 'password' in weak.json()

        bad_role = admin_client.post(f'{ADMIN}/users/', {
            'username': 'role',
            'email': 'role@example.com',
            'password': 'StrongPass1!',
            'user_type': 'superuser',
        }, format='json')
        assert bad_role.status_code == 400
        assert 'user_type' in bad_role.json()

    def test_detail_get_returns_user_and_requires_admin(self, admin_client, jwt_client_factory):
        target = CustomUserFactory()

        resp = admin_client.get(f'{ADMIN}/users/{target.id}/')
        assert resp.status_code == 200
        assert resp.json()['username'] == target.username

        non_admin = jwt_client_factory(CustomUserFactory())
        assert non_admin.get(f'{ADMIN}/users/{target.id}/').status_code == 403
        assert non_admin.patch(
            f'{ADMIN}/users/{target.id}/', {'is_active': False}, format='json'
        ).status_code == 403

    def test_detail_patch_updates_role_status_and_names(self, admin_client):
        target = CustomUserFactory(user_type='customer', is_active=True)

        resp = admin_client.patch(f'{ADMIN}/users/{target.id}/', {
            'user_type': 'admin',
            'first_name': 'Renamed',
            'last_name': 'Person',
        }, format='json')

        assert resp.status_code == 200
        assert resp.json()['user_type'] == 'admin'
        target.refresh_from_db()
        assert target.user_type == 'admin'
        assert target.first_name == 'Renamed'
        assert target.last_name == 'Person'

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'is_active': False}, format='json'
        )
        assert resp.status_code == 200
        target.refresh_from_db()
        assert target.is_active is False
        assert AuditLog.objects.filter(
            action='update', model_name='CustomUser', object_id=str(target.id)
        ).exists()

    def test_detail_patch_rejects_invalid_role_and_unknown_user(self, admin_client):
        target = CustomUserFactory()

        assert admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'root'}, format='json'
        ).status_code == 400
        # Unknown fields are rejected instead of silently ignored.
        assert admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'is_staff': True}, format='json'
        ).status_code == 400
        # A non-object body is a 400, not a server error.
        assert admin_client.patch(
            f'{ADMIN}/users/{target.id}/', [{'user_type': 'admin'}], format='json'
        ).status_code == 400

        unknown = uuid.uuid4()
        assert admin_client.get(f'{ADMIN}/users/{unknown}/').status_code == 404
        assert admin_client.patch(
            f'{ADMIN}/users/{unknown}/', {'is_active': False}, format='json'
        ).status_code == 404

    def test_patch_to_student_creates_missing_student_profile(self, admin_client):
        target = CustomUserFactory(user_type='customer')
        assert not Student.objects.filter(user=target).exists()

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'student'}, format='json'
        )

        assert resp.status_code == 200
        assert Student.objects.filter(user=target).exists()

    def test_patch_away_from_student_removes_bare_profile(self, admin_client):
        target = CustomUserFactory(user_type='student')
        assert Student.objects.filter(user=target).exists()

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'customer'}, format='json'
        )

        assert resp.status_code == 200
        assert not Student.objects.filter(user=target).exists()

    def test_patch_away_from_student_keeps_profile_with_products(self, admin_client):
        target = CustomUserFactory(user_type='student')
        ProductFactory(student=target.student_profile)

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'user_type': 'customer'}, format='json'
        )

        assert resp.status_code == 200
        # Products cascade from the profile, so it must survive.
        assert Student.objects.filter(user=target).exists()

    def test_noop_patch_is_not_audited(self, admin_client):
        target = CustomUserFactory(first_name='Same')
        audits = AuditLog.objects.filter(object_id=str(target.id)).count()

        resp = admin_client.patch(
            f'{ADMIN}/users/{target.id}/', {'first_name': 'Same'}, format='json'
        )

        assert resp.status_code == 200
        assert AuditLog.objects.filter(object_id=str(target.id)).count() == audits

    def test_patch_self_protection(self, admin_client, admin_user):
        resp = admin_client.patch(
            f'{ADMIN}/users/{admin_user.id}/', {'is_active': False}, format='json'
        )
        assert resp.status_code == 400
        admin_user.refresh_from_db()
        assert admin_user.is_active is True

        resp = admin_client.patch(
            f'{ADMIN}/users/{admin_user.id}/', {'user_type': 'customer'}, format='json'
        )
        assert resp.status_code == 400
        admin_user.refresh_from_db()
        assert admin_user.user_type == 'admin'

        # Non-protected fields on yourself still update.
        resp = admin_client.patch(
            f'{ADMIN}/users/{admin_user.id}/', {'first_name': 'Self'}, format='json'
        )
        assert resp.status_code == 200
        admin_user.refresh_from_db()
        assert admin_user.first_name == 'Self'

    def test_patch_protects_the_last_admin_account(self, jwt_client_factory):
        staff = CustomUserFactory(is_staff=True, user_type='student')
        client = jwt_client_factory(staff)
        only_admin = CustomUserFactory(user_type='admin')

        for payload in ({'user_type': 'customer'}, {'is_active': False}):
            resp = client.patch(
                f'{ADMIN}/users/{only_admin.id}/', payload, format='json'
            )
            assert resp.status_code == 400
        only_admin.refresh_from_db()
        assert only_admin.user_type == 'admin'
        assert only_admin.is_active is True

        # Once another active admin exists the change goes through.
        CustomUserFactory(user_type='admin')
        assert client.patch(
            f'{ADMIN}/users/{only_admin.id}/', {'user_type': 'customer'}, format='json'
        ).status_code == 200

    def test_status_and_suspend_cannot_deactivate_self(self, admin_client, admin_user):
        resp = admin_client.put(
            f'{ADMIN}/users/{admin_user.id}/status/', {'status': 'inactive'}, format='json'
        )
        assert resp.status_code == 400

        resp = admin_client.post(f'{ADMIN}/users/{admin_user.id}/suspend/', {}, format='json')
        assert resp.status_code == 400

        admin_user.refresh_from_db()
        assert admin_user.is_active is True

    def test_status_and_suspend_protect_the_last_admin(self, jwt_client_factory):
        staff = CustomUserFactory(is_staff=True, user_type='student')
        client = jwt_client_factory(staff)
        only_admin = CustomUserFactory(user_type='admin')

        assert client.put(
            f'{ADMIN}/users/{only_admin.id}/status/', {'status': 'inactive'}, format='json'
        ).status_code == 400
        assert client.post(
            f'{ADMIN}/users/{only_admin.id}/suspend/', {}, format='json'
        ).status_code == 400
        only_admin.refresh_from_db()
        assert only_admin.is_active is True

        CustomUserFactory(user_type='admin')
        assert client.put(
            f'{ADMIN}/users/{only_admin.id}/status/', {'status': 'inactive'}, format='json'
        ).status_code == 200

    def test_status_endpoints_return_404_for_unknown_or_malformed_ids(self, admin_client):
        unknown = uuid.uuid4()

        assert admin_client.put(
            f'{ADMIN}/users/{unknown}/status/', {'status': 'inactive'}, format='json'
        ).status_code == 404
        assert admin_client.post(
            f'{ADMIN}/users/{unknown}/suspend/', {}, format='json'
        ).status_code == 404
        assert admin_client.post(
            f'{ADMIN}/users/{unknown}/activate/', {}, format='json'
        ).status_code == 404
        assert admin_client.put(
            f'{ADMIN}/users/not-a-uuid/status/', {'status': 'inactive'}, format='json'
        ).status_code == 404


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


class TestSystemAPI:
    def test_system_health_reports_each_section(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/system/health/')

        assert resp.status_code == 200
        body = resp.json()
        assert body['database_status'] == 'healthy'
        assert body['cache_status'] == 'healthy'
        assert 'total' in body['storage_usage']
        assert 'total' in body['memory_usage']
        assert body['active_users'] == 0

    def test_system_health_reports_cache_failure(self, admin_client, monkeypatch):
        class _BrokenCache:
            def set(self, *args, **kwargs):
                raise RuntimeError('cache down')

        monkeypatch.setattr('adminapp.views.cache', _BrokenCache())

        resp = admin_client.get(f'{ADMIN}/system/health/')

        assert resp.status_code == 200
        assert resp.json()['cache_status'] == 'error'

    def test_backup_and_restore_are_audited(self, admin_client):
        resp = admin_client.post(f'{ADMIN}/system/backup/', {}, format='json')
        assert resp.status_code == 200
        backup_id = resp.json()['backup_id']

        resp = admin_client.post(f'{ADMIN}/system/restore/{backup_id}/', {}, format='json')

        assert resp.status_code == 200
        assert AuditLog.objects.filter(object_id=backup_id).count() == 2

    def test_backup_writes_a_real_dump_under_private_media(self, admin_client, settings):
        product = ProductFactory(title='Backup probe')

        resp = admin_client.post(f'{ADMIN}/system/backup/', {}, format='json')

        assert resp.status_code == 200
        body = resp.json()
        path = (
            Path(settings.MEDIA_ROOT)
            / settings.MEDIA_PRIVATE_PREFIX
            / 'backups'
            / f"{body['backup_id']}.json"
        )
        assert path.is_file()
        assert body['size'] == path.stat().st_size
        records = json.loads(path.read_text(encoding='utf-8'))
        assert any(
            record['model'] == 'products.product' and record['pk'] == product.pk
            for record in records
        )

    def test_restore_recovers_deleted_data(self, admin_client):
        product = ProductFactory(title='Restore probe')
        backup_id = admin_client.post(
            f'{ADMIN}/system/backup/', {}, format='json'
        ).json()['backup_id']
        Product.objects.filter(pk=product.pk).delete()

        resp = admin_client.post(
            f'{ADMIN}/system/restore/{backup_id}/', {}, format='json'
        )

        assert resp.status_code == 200
        assert Product.objects.filter(pk=product.pk, title='Restore probe').exists()

    @pytest.mark.parametrize('backup_id', ['does_not_exist', '..'])
    def test_restore_rejects_unknown_or_unsafe_ids(self, admin_client, backup_id):
        resp = admin_client.post(
            f'{ADMIN}/system/restore/{backup_id}/', {}, format='json'
        )

        assert resp.status_code == 404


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
