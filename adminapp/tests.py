import pytest
from django.contrib.auth.models import Group
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from adminapp.views import is_staff_or_admin
from tests.factories import CustomUserFactory
from users.models import CustomUser

pytestmark = pytest.mark.django_db


def test_traditional_admin_views_require_authorization(client):
    user = CustomUser.objects.create_user(
        email="regular@example.com",
        username="regular",
        first_name="Regular",
        password="StrongPass1!",
    )
    client.force_login(user)

    assert client.get("/api/admin/").status_code == 302
    assert client.get("/api/admin/web/users/").status_code == 403


def test_traditional_admin_guard_allows_staff_or_admin():
    staff_user = CustomUser.objects.create_user(
        email="staff@example.com",
        username="staff",
        first_name="Staff",
        password="StrongPass1!",
        is_staff=True,
    )
    admin_user = CustomUser.objects.create_user(
        email="appadmin@example.com",
        username="appadmin",
        first_name="App Admin",
        password="StrongPass1!",
        user_type="admin",
    )

    assert is_staff_or_admin(staff_user) is True
    assert is_staff_or_admin(admin_user) is True


def _jwt_client(user, **claims):
    """JWT-authenticated API client, with optional extra token claims."""
    client = APIClient()
    token = AccessToken.for_user(user)
    for key, value in claims.items():
        token[key] = value
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


@pytest.fixture
def admin_api_client(settings):
    settings.SECURE_SSL_REDIRECT = False
    admin = CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')
    return _jwt_client(admin)


# S1: admin API endpoints must keep the project-wide 2FA permission.

def test_admin_api_allows_admin_without_2fa(settings):
    settings.SECURE_SSL_REDIRECT = False
    admin = CustomUserFactory(is_staff=True, user_type='admin')

    assert _jwt_client(admin).get('/api/admin/dashboard/').status_code == 200


def test_admin_api_requires_verified_2fa_claim_when_enabled(settings):
    settings.SECURE_SSL_REDIRECT = False
    admin = CustomUserFactory(
        is_staff=True, user_type='admin', two_factor_enabled=True
    )

    assert _jwt_client(admin).get('/api/admin/dashboard/').status_code == 403
    assert _jwt_client(admin, **{'2fa': False}).get(
        '/api/admin/dashboard/'
    ).status_code == 403
    assert _jwt_client(admin, **{'2fa': True}).get(
        '/api/admin/dashboard/'
    ).status_code == 200


# I3: user_type is the app-level admin definition; legacy is_staff accounts
# keep working and 2FA is still required on top.

def test_admin_api_allows_role_admin_without_staff(settings):
    settings.SECURE_SSL_REDIRECT = False
    admin = CustomUserFactory(user_type='admin', is_staff=False)

    assert _jwt_client(admin).get('/api/admin/dashboard/').status_code == 200


def test_admin_api_allows_legacy_staff_account(settings):
    settings.SECURE_SSL_REDIRECT = False
    staff = CustomUserFactory(user_type='student', is_staff=True)

    assert _jwt_client(staff).get('/api/admin/dashboard/').status_code == 200


def test_admin_api_rejects_non_admin(settings):
    settings.SECURE_SSL_REDIRECT = False
    student = CustomUserFactory(user_type='student', is_staff=False)

    assert _jwt_client(student).get('/api/admin/dashboard/').status_code == 403


def test_role_admin_without_staff_still_needs_2fa(settings):
    settings.SECURE_SSL_REDIRECT = False
    admin = CustomUserFactory(
        user_type='admin', is_staff=False, two_factor_enabled=True
    )

    assert _jwt_client(admin, **{'2fa': False}).get(
        '/api/admin/dashboard/'
    ).status_code == 403
    assert _jwt_client(admin, **{'2fa': True}).get(
        '/api/admin/dashboard/'
    ).status_code == 200


# B10: bad ids and parameters must be 404/400, never 500.

def test_unknown_admin_targets_return_404(admin_api_client):
    assert admin_api_client.post(
        '/api/admin/products/999999/remove/'
    ).status_code == 404
    assert admin_api_client.post(
        '/api/admin/verifications/999999/approve/'
    ).status_code == 404
    assert admin_api_client.post(
        '/api/admin/reports/999999/resolve/'
    ).status_code == 404


def test_invalid_admin_query_params_return_400(admin_api_client):
    assert admin_api_client.get(
        '/api/admin/products/', {'page': 'abc'}
    ).status_code == 400
    assert admin_api_client.get(
        '/api/admin/analytics/', {'start_date': 'not-a-date'}
    ).status_code == 400


@pytest.mark.parametrize('url,params', [
    ('/api/admin/orders/', {'page_size': 'abc'}),
    ('/api/admin/verifications/', {'page': 'abc'}),
    ('/api/admin/reports/', {'page_size': 'abc'}),
    ('/api/admin/audit-logs/', {'page_size': 'abc'}),
])
def test_malformed_pagination_returns_400(admin_api_client, url, params):
    assert admin_api_client.get(url, params).status_code == 400


@pytest.mark.parametrize('page_size', ['0', '-5'])
def test_non_positive_page_size_is_clamped(admin_api_client, page_size):
    resp = admin_api_client.get('/api/admin/products/', {'page_size': page_size})

    assert resp.status_code == 200


# B9: the HTML admin pages must render for staff and stay closed to others.

def test_staff_html_admin_pages_render(client):
    staff = CustomUserFactory(is_staff=True)
    group = Group.objects.create(name='support')
    client.force_login(staff)

    urls = [
        '/api/admin/',
        '/api/admin/web/users/',
        f'/api/admin/web/users/{staff.id}/',
        f'/api/admin/web/users/{staff.id}/delete/',
        f'/api/admin/web/users/{staff.id}/assign_role/',
        f'/api/admin/web/users/{staff.id}/permissions/',
        '/api/admin/web/groups/',
        f'/api/admin/web/groups/{group.id}/',
        f'/api/admin/web/groups/{group.id}/delete/',
        f'/api/admin/web/groups/{group.id}/permissions/',
        '/api/admin/web/activity_logs/',
    ]
    for url in urls:
        assert client.get(url).status_code == 200, url


def test_non_staff_html_admin_pages_are_denied(client):
    user = CustomUserFactory()
    group = Group.objects.create(name='support')
    client.force_login(user)

    urls = [
        '/api/admin/',
        '/api/admin/web/users/',
        f'/api/admin/web/users/{user.id}/',
        f'/api/admin/web/users/{user.id}/permissions/',
        '/api/admin/web/groups/',
        f'/api/admin/web/groups/{group.id}/permissions/',
        '/api/admin/web/activity_logs/',
    ]
    for url in urls:
        assert client.get(url).status_code in (302, 403), url


# WI-9: assign_role must offer existing groups and assign the chosen one.

def test_assign_role_assigns_existing_group(client):
    staff = CustomUserFactory(is_staff=True)
    target = CustomUserFactory()
    Group.objects.create(name='support')
    client.force_login(staff)

    resp = client.post(
        f'/api/admin/web/users/{target.id}/assign_role/',
        {'role': 'support'},
    )

    assert resp.status_code == 302
    assert list(target.groups.values_list('name', flat=True)) == ['support']

