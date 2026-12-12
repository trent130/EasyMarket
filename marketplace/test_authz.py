import json

import pytest
from asgiref.sync import async_to_sync
from channels.security.websocket import AllowedHostsOriginValidator
from channels.testing import WebsocketCommunicator
from rest_framework_simplejwt.tokens import AccessToken

from products.models import Product
from students.authentication import JWTAuthMiddleware
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


def _token(user):
    return str(AccessToken.for_user(user))


def _auth(user):
    return {'HTTP_AUTHORIZATION': f'Bearer {_token(user)}'}


def _seller():
    user = CustomUserFactory(user_type='student')
    return user, user.student_profile


class TestTextbookViewSetAuthorization:
    def _textbook(self, seller, isbn='9780000000001', **kwargs):
        return ProductFactory(student=seller, isbn=isbn, **kwargs)

    def test_detail_resolves_by_isbn(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.get(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(user)
        )
        assert resp.status_code == 200
        assert resp.json()['id'] == textbook.id

    def test_owner_can_update_by_isbn(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Updated title'},
            content_type='application/json',
            **_auth(user),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.title == 'Updated title'

    def test_other_seller_cannot_update(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Hijacked'},
            content_type='application/json',
            **_auth(other_user),
        )
        assert resp.status_code == 403
        textbook.refresh_from_db()
        assert textbook.title != 'Hijacked'

    def test_other_seller_cannot_delete(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(other_user)
        )
        assert resp.status_code == 403
        assert Product.objects.filter(pk=textbook.pk).exists()

    def test_owner_can_delete(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(user)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=textbook.pk).exists()

    def test_student_field_is_not_writable(self, client):
        user, seller = _seller()
        _, other_seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'student': other_seller.id},
            content_type='application/json',
            **_auth(user),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.student_id == seller.id

    def test_anonymous_cannot_write(self, client):
        _, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Anon'},
            content_type='application/json',
        )
        assert resp.status_code == 401


class TestJWTAuthMiddleware:
    def _resolve_user(self, query_string):
        captured = []

        async def app(scope, receive, send):
            captured.append(scope['user'])

        scope = {'type': 'websocket', 'query_string': query_string}
        async_to_sync(JWTAuthMiddleware(app))(scope, None, None)
        return captured[0]

    def test_valid_token_authenticates(self):
        user = CustomUserFactory()
        resolved = self._resolve_user(f'token={_token(user)}'.encode())
        assert resolved.pk == user.pk

    def test_missing_token_is_anonymous(self):
        resolved = self._resolve_user(b'')
        assert resolved.is_authenticated is False

    def test_invalid_token_is_anonymous(self):
        resolved = self._resolve_user(b'token=not-a-jwt')
        assert resolved.is_authenticated is False

    def test_inactive_user_is_anonymous(self):
        user = CustomUserFactory()
        token = _token(user)
        user.is_active = False
        user.save(update_fields=['is_active'])
        resolved = self._resolve_user(f'token={token}'.encode())
        assert resolved.is_authenticated is False


class TestWebsocketOriginValidator:
    @staticmethod
    async def _accepting_app(scope, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})

    def _connect(self, headers):
        communicator = WebsocketCommunicator(
            AllowedHostsOriginValidator(self._accepting_app),
            '/ws/',
            headers=headers,
        )
        return async_to_sync(communicator.connect)()

    def test_allowed_origin_passes(self):
        assert self._connect([(b'origin', b'http://localhost')]) == (True, None)

    def test_foreign_origin_rejected(self):
        connected, _ = self._connect([(b'origin', b'http://evil.example.com')])
        assert connected is False

    def test_missing_origin_rejected(self):
        connected, _ = self._connect([])
        assert connected is False
