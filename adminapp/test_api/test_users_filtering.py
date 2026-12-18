"""API behaviour of the admin dashboard endpoints."""

import pytest

from tests.factories import (
    CustomUserFactory,
)

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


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
