import pytest

from events.models import CalendarEvent
from tests.factories import CustomUserFactory, ProductFactory, StudentFactory

pytestmark = pytest.mark.django_db

EVENTS_URL = '/api/calendar/events/'


def detail_url(pk):
    return f'{EVENTS_URL}{pk}/'


@pytest.fixture
def user():
    return CustomUserFactory()


@pytest.fixture
def other_user():
    return CustomUserFactory()


@pytest.fixture
def user_product(user):
    return ProductFactory(student=StudentFactory(user=user))


@pytest.fixture
def other_product(other_user):
    return ProductFactory(student=StudentFactory(user=other_user))


@pytest.fixture
def event(user):
    return CalendarEvent.objects.create(
        user=user,
        title='Launch day',
        description='First release',
        date='2026-05-01',
        event_type='product_launch',
    )


@pytest.fixture
def other_event(other_user):
    return CalendarEvent.objects.create(
        user=other_user,
        title='Someone else',
        date='2026-05-02',
    )


class TestCalendarEventCrud:
    def test_create_event(self, jwt_client_factory, user, user_product):
        client = jwt_client_factory(user)
        payload = {
            'title': 'Summer sale',
            'description': 'Everything off',
            'date': '2026-06-15',
            'event_type': 'sale',
            'product_id': user_product.id,
        }

        response = client.post(EVENTS_URL, payload, format='json')

        assert response.status_code == 201
        assert set(response.data) == {
            'id', 'title', 'description', 'date', 'event_type',
            'product_id', 'created_at',
        }
        assert response.data['title'] == 'Summer sale'
        assert response.data['date'] == '2026-06-15'
        assert response.data['event_type'] == 'sale'
        assert response.data['product_id'] == user_product.id
        saved = CalendarEvent.objects.get(pk=response.data['id'])
        assert saved.user == user

    def test_create_uses_defaults(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL, {'title': 'Note', 'date': '2026-01-02'}, format='json'
        )

        assert response.status_code == 201
        assert response.data['event_type'] == 'other'
        assert response.data['description'] == ''
        assert response.data['product_id'] is None

    def test_list_is_paginated_and_own_only(
        self, jwt_client_factory, user, event, other_event
    ):
        client = jwt_client_factory(user)

        response = client.get(EVENTS_URL)

        assert response.status_code == 200
        assert {'count', 'next', 'previous', 'results'} <= set(response.data)
        assert response.data['count'] == 1
        assert [row['id'] for row in response.data['results']] == [event.id]

    def test_list_uses_project_page_size(self, jwt_client_factory, user):
        for day in range(1, 12):
            CalendarEvent.objects.create(
                user=user, title=f'Event {day}', date=f'2026-03-{day:02d}'
            )
        client = jwt_client_factory(user)

        response = client.get(EVENTS_URL)

        assert response.status_code == 200
        assert response.data['count'] == 11
        assert len(response.data['results']) == 10
        assert response.data['next'] is not None

    def test_retrieve(self, jwt_client_factory, user, event):
        client = jwt_client_factory(user)

        response = client.get(detail_url(event.id))

        assert response.status_code == 200
        assert response.data['id'] == event.id
        assert response.data['title'] == 'Launch day'

    def test_patch(self, jwt_client_factory, user, event):
        client = jwt_client_factory(user)

        response = client.patch(
            detail_url(event.id), {'title': 'Moved', 'date': '2026-07-09'}, format='json'
        )

        assert response.status_code == 200
        event.refresh_from_db()
        assert event.title == 'Moved'
        assert event.date.isoformat() == '2026-07-09'

    def test_delete(self, jwt_client_factory, user, event):
        client = jwt_client_factory(user)

        response = client.delete(detail_url(event.id))

        assert response.status_code == 204
        assert not CalendarEvent.objects.filter(pk=event.id).exists()

    def test_put_not_allowed(self, jwt_client_factory, user, event):
        client = jwt_client_factory(user)

        response = client.put(detail_url(event.id), {}, format='json')

        assert response.status_code == 405


class TestCrossUserIsolation:
    def test_retrieve_other_users_event_404(
        self, jwt_client_factory, user, other_event
    ):
        client = jwt_client_factory(user)

        response = client.get(detail_url(other_event.id))

        assert response.status_code == 404

    def test_patch_other_users_event_404(self, jwt_client_factory, user, other_event):
        client = jwt_client_factory(user)

        response = client.patch(
            detail_url(other_event.id), {'title': 'hijack'}, format='json'
        )

        assert response.status_code == 404
        other_event.refresh_from_db()
        assert other_event.title == 'Someone else'

    def test_delete_other_users_event_404(self, jwt_client_factory, user, other_event):
        client = jwt_client_factory(user)

        response = client.delete(detail_url(other_event.id))

        assert response.status_code == 404
        assert CalendarEvent.objects.filter(pk=other_event.id).exists()

    def test_list_excludes_other_users_events(
        self, jwt_client_factory, user, other_event
    ):
        client = jwt_client_factory(user)

        response = client.get(EVENTS_URL)

        assert response.status_code == 200
        assert response.data['results'] == []


class TestAuthentication:
    @pytest.mark.parametrize('method,url_kwargs', [
        ('get', {}),
        ('post', {}),
        ('get', {'pk': True}),
        ('patch', {'pk': True}),
        ('delete', {'pk': True}),
    ])
    def test_unauthenticated_401(
        self, api_client, user, event, method, url_kwargs
    ):
        url = detail_url(event.id) if url_kwargs.get('pk') else EVENTS_URL

        response = getattr(api_client, method)(url)

        assert response.status_code == 401


class TestValidation:
    def test_blank_title_rejected(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL, {'title': '   ', 'date': '2026-01-01'}, format='json'
        )

        assert response.status_code == 400
        assert 'title' in response.data
        assert not CalendarEvent.objects.exists()

    def test_missing_title_rejected(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(EVENTS_URL, {'date': '2026-01-01'}, format='json')

        assert response.status_code == 400
        assert 'title' in response.data

    def test_bad_date_rejected(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL, {'title': 'Bad date', 'date': '2026-13-45'}, format='json'
        )

        assert response.status_code == 400
        assert 'date' in response.data

    def test_unknown_event_type_rejected(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL,
            {'title': 'Mystery', 'date': '2026-01-01', 'event_type': 'party'},
            format='json',
        )

        assert response.status_code == 400
        assert 'event_type' in response.data

    def test_other_users_product_rejected(
        self, jwt_client_factory, user, other_product
    ):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL,
            {
                'title': 'Borrowed product',
                'date': '2026-01-01',
                'product_id': other_product.id,
            },
            format='json',
        )

        assert response.status_code == 400
        assert 'product_id' in response.data
        assert not CalendarEvent.objects.exists()

    def test_unknown_product_rejected(self, jwt_client_factory, user):
        client = jwt_client_factory(user)

        response = client.post(
            EVENTS_URL,
            {'title': 'Ghost product', 'date': '2026-01-01', 'product_id': 999999},
            format='json',
        )

        assert response.status_code == 400
        assert 'product_id' in response.data

    def test_patch_to_other_users_product_rejected(
        self, jwt_client_factory, user, event, other_product
    ):
        client = jwt_client_factory(user)

        response = client.patch(
            detail_url(event.id), {'product_id': other_product.id}, format='json'
        )

        assert response.status_code == 400
        assert 'product_id' in response.data
        event.refresh_from_db()
        assert event.product_id is None
