"""API behaviour of the admin dashboard endpoints."""
import uuid

import pytest
from django.contrib.auth.hashers import check_password

from adminapp.models import AuditLog
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
)
from users.models import CustomUser, Student

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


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
