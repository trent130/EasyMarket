import json
from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.security.websocket import AllowedHostsOriginValidator
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from chat.models import Conversation
from marketplace.models import Review
from marketplace.routing import websocket_urlpatterns
from products.models import Product
from students.authentication import JWTAuthMiddleware
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
    ReviewFactory,
)

pytestmark = pytest.mark.django_db


def _token(user):
    return str(AccessToken.for_user(user))


def _token_with(user, token_version=None, two_factor=None):
    token = AccessToken.for_user(user)
    if token_version is not None:
        token['token_version'] = token_version
    if two_factor is not None:
        token['2fa'] = two_factor
    return str(token)


def _auth(user):
    return {'HTTP_AUTHORIZATION': f'Bearer {_token(user)}'}


def _ws_app():
    return JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


def _marketplace_path(user=None):
    query = f'?token={_token(user)}' if user else ''
    return f'/ws/marketplace/{query}'


def _chat_path(conversation, user=None):
    query = f'?token={_token(user)}' if user else ''
    return f'/ws/chat/{conversation.id}/{query}'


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
        assert resp.status_code == 404
        textbook.refresh_from_db()
        assert textbook.title != 'Hijacked'

    def test_other_seller_cannot_delete(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(other_user)
        )
        assert resp.status_code == 404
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


@pytest.mark.django_db(transaction=True)
class TestJWTAuthMiddleware:
    def _resolve_user(self, query_string=b'', subprotocols=None):
        captured = []

        async def app(scope, receive, send):
            captured.append(scope['user'])

        scope = {'type': 'websocket', 'query_string': query_string}
        if subprotocols is not None:
            scope['subprotocols'] = subprotocols
        async_to_sync(JWTAuthMiddleware(app))(scope, None, None)
        return captured[0]

    def test_valid_token_authenticates(self):
        user = CustomUserFactory()
        resolved = self._resolve_user(f'token={_token(user)}'.encode())
        assert resolved.pk == user.pk

    def test_valid_token_in_subprotocol_authenticates(self):
        user = CustomUserFactory()
        resolved = self._resolve_user(subprotocols=['access_token', _token(user)])
        assert resolved.pk == user.pk

    def test_invalid_subprotocol_token_is_anonymous(self):
        resolved = self._resolve_user(subprotocols=['access_token', 'not-a-jwt'])
        assert resolved.is_authenticated is False

    def test_subprotocol_marker_without_token_falls_back_to_query(self):
        user = CustomUserFactory()
        resolved = self._resolve_user(
            f'token={_token(user)}'.encode(), subprotocols=['access_token']
        )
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


class TestWebsocketTokenHardening:
    """WS auth enforces the same revocation and 2FA checks as HTTP."""

    def _connect(self, token):
        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), f'/ws/marketplace/?token={token}'
            )
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        return async_to_sync(scenario)()

    def test_stale_token_version_rejected(self):
        user = CustomUserFactory()
        user.token_version = 1
        user.save(update_fields=['token_version'])

        connected, code = self._connect(_token_with(user, token_version=0))

        assert connected is False
        assert code == 4403

    def test_current_token_version_accepted(self):
        user = CustomUserFactory()
        user.token_version = 2
        user.save(update_fields=['token_version'])

        connected, _ = self._connect(_token_with(user, token_version=2))

        assert connected is True

    def test_missing_2fa_claim_rejected_when_2fa_required(self):
        user = CustomUserFactory(user_type='student')
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_enabled'])

        connected, code = self._connect(_token_with(user))

        assert connected is False
        assert code == 4403

    def test_false_2fa_claim_rejected_when_2fa_required(self):
        user = CustomUserFactory(user_type='student')
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_enabled'])

        connected, code = self._connect(_token_with(user, two_factor=False))

        assert connected is False
        assert code == 4403

    def test_2fa_claim_accepted_when_2fa_required(self):
        user = CustomUserFactory(user_type='student')
        user.two_factor_enabled = True
        user.save(update_fields=['two_factor_enabled'])

        connected, _ = self._connect(_token_with(user, two_factor=True))

        assert connected is True


class TestWebsocketOriginValidator:
    @staticmethod
    async def _accepting_app(scope, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})

    def _connect(self, headers, validator=AllowedHostsOriginValidator):
        communicator = WebsocketCommunicator(
            validator(self._accepting_app),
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

    def test_frontend_origin_passes(self, settings):
        settings.FRONTEND_URL = 'https://frontend.example.com'
        from students.asgi import AllowedHostsAndFrontendOriginValidator

        assert self._connect(
            [(b'origin', b'https://frontend.example.com')],
            validator=AllowedHostsAndFrontendOriginValidator,
        ) == (True, None)

    def test_frontend_url_path_is_ignored(self, settings):
        settings.FRONTEND_URL = 'https://frontend.example.com/app/'
        from students.asgi import allowed_ws_origins

        assert 'https://frontend.example.com' in allowed_ws_origins()

    def test_allowed_host_still_passes_with_frontend_configured(self, settings):
        settings.FRONTEND_URL = 'https://frontend.example.com'
        from students.asgi import AllowedHostsAndFrontendOriginValidator

        assert self._connect(
            [(b'origin', b'http://localhost')],
            validator=AllowedHostsAndFrontendOriginValidator,
        ) == (True, None)

    def test_foreign_origin_rejected_with_frontend_configured(self, settings):
        settings.FRONTEND_URL = 'https://frontend.example.com'
        from students.asgi import AllowedHostsAndFrontendOriginValidator

        connected, _ = self._connect(
            [(b'origin', b'https://evil.example.com')],
            validator=AllowedHostsAndFrontendOriginValidator,
        )
        assert connected is False


@pytest.mark.django_db(transaction=True)
class TestMarketplaceConsumer:
    def test_anonymous_connection_rejected(self):
        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path())
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, code = async_to_sync(scenario)()
        assert connected is False
        assert code == 4403

    def test_authenticated_connection_accepted(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, _ = async_to_sync(scenario)()
        assert connected is True

    def test_token_subprotocol_accepted_and_echoed(self):
        user = CustomUserFactory()

        async def scenario():
            # No query string: the token is only offered as a subprotocol.
            communicator = WebsocketCommunicator(
                _ws_app(),
                '/ws/marketplace/',
                subprotocols=['access_token', _token(user)],
            )
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, subprotocol = async_to_sync(scenario)()
        assert connected is True
        assert subprotocol == 'access_token'

    def test_invalid_subprotocol_token_rejected(self):
        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(),
                '/ws/marketplace/',
                subprotocols=['access_token', 'not-a-jwt'],
            )
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, code = async_to_sync(scenario)()
        assert connected is False
        assert code == 4403

    def test_heartbeat_acknowledged(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({'type': 'HEARTBEAT'}))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)() == {'type': 'HEARTBEAT_ACK'}

    def test_client_product_update_is_not_rebroadcast(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({
                    'type': 'product_update',
                    'product_id': 1,
                    'action': 'delete',
                    'data': {'title': 'spoofed'},
                }))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        response = async_to_sync(scenario)()
        assert response['type'] == 'ERROR'

    def test_batch_payload_must_be_a_list(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({
                    'type': 'BATCH',
                    'payload': {'not': 'a list'},
                }))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)()['type'] == 'ERROR'

    def test_invalid_json_is_rejected(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data='not json')
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)()['type'] == 'ERROR'

    def test_binary_frame_returns_error(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(bytes_data=b'\x00\x01')
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        response = async_to_sync(scenario)()
        assert response['type'] == 'ERROR'

    def test_server_side_product_update_is_pushed(self):
        user = CustomUserFactory()

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _marketplace_path(user))
            try:
                assert (await communicator.connect())[0] is True
                await get_channel_layer().group_send(
                    'marketplace_updates',
                    {
                        'type': 'product_update',
                        'payload': {'products': [{'id': 42, 'title': 'Pushed'}]},
                    },
                )
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)() == {
            'type': 'PRODUCT_UPDATE',
            'payload': {'products': [{'id': 42, 'title': 'Pushed'}]},
        }


@pytest.mark.django_db(transaction=True)
class TestChatConsumer:
    def _conversation(self, *participants):
        conversation = Conversation.objects.create()
        conversation.participants.add(*participants)
        return conversation

    def test_anonymous_connection_rejected(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(_ws_app(), _chat_path(conversation))
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, code = async_to_sync(scenario)()
        assert connected is False
        assert code == 4403

    def test_non_member_connection_rejected(self):
        member = CustomUserFactory()
        outsider = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, outsider)
            )
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, code = async_to_sync(scenario)()
        assert connected is False
        assert code == 4403

    def test_member_connection_with_subprotocol_accepted(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(),
                f'/ws/chat/{conversation.id}/',
                subprotocols=['access_token', _token(member)],
            )
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, subprotocol = async_to_sync(scenario)()
        assert connected is True
        assert subprotocol == 'access_token'

    def test_member_connection_accepted_and_message_broadcast(self):
        member = CustomUserFactory()
        other = CustomUserFactory()
        conversation = self._conversation(member, other)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, member)
            )
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({'message': 'hello'}))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        response = async_to_sync(scenario)()
        assert response['type'] == 'CHAT_MESSAGE'
        assert response['payload']['content'] == 'hello'
        assert response['payload']['sender_id'] == str(member.id)

    def test_heartbeat_acknowledged(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, member)
            )
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({'type': 'HEARTBEAT'}))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)() == {'type': 'HEARTBEAT_ACK'}

    def test_unknown_message_type_returns_error(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, member)
            )
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({'type': 'NOPE'}))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)()['type'] == 'ERROR'

    def test_payload_envelope_message_is_broadcast(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, member)
            )
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({
                    'type': 'CHAT_MESSAGE',
                    'payload': {'message': 'enveloped'},
                }))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        response = async_to_sync(scenario)()
        assert response['type'] == 'CHAT_MESSAGE'
        assert response['payload']['content'] == 'enveloped'

    def test_non_string_chat_message_returns_error(self):
        member = CustomUserFactory()
        conversation = self._conversation(member)

        async def scenario():
            communicator = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, member)
            )
            try:
                assert (await communicator.connect())[0] is True
                await communicator.send_to(text_data=json.dumps({
                    'type': 'CHAT_MESSAGE',
                    'payload': {'message': 123},
                }))
                return json.loads(await communicator.receive_from())
            finally:
                await communicator.disconnect()

        assert async_to_sync(scenario)()['type'] == 'ERROR'

    def test_message_is_persisted_and_broadcast_to_both_participants(self):
        from chat.models import Message

        sender_user = CustomUserFactory()
        receiver_user = CustomUserFactory()
        conversation = self._conversation(sender_user, receiver_user)

        async def scenario():
            sender = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, sender_user)
            )
            receiver = WebsocketCommunicator(
                _ws_app(), _chat_path(conversation, receiver_user)
            )
            try:
                assert (await sender.connect())[0] is True
                assert (await receiver.connect())[0] is True
                await sender.send_to(text_data=json.dumps({'message': 'hi both'}))
                return (
                    json.loads(await sender.receive_from()),
                    json.loads(await receiver.receive_from()),
                )
            finally:
                await sender.disconnect()
                await receiver.disconnect()

        from_sender, from_receiver = async_to_sync(scenario)()

        assert from_sender['payload']['content'] == 'hi both'
        assert from_receiver['payload']['content'] == 'hi both'
        assert from_receiver['payload']['sender_id'] == str(sender_user.id)
        assert Message.objects.filter(
            conversation=conversation,
            sender=sender_user,
            content='hi both',
        ).exists()


@pytest.mark.django_db(transaction=True)
class TestAsgiWebsocketStack:
    def _connect(self, user, origin):
        from students.asgi import application

        headers = [(b'origin', origin)] if origin else []
        communicator = WebsocketCommunicator(
            application, _marketplace_path(user), headers=headers
        )

        async def scenario():
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        return async_to_sync(scenario)()

    def test_foreign_origin_rejected(self):
        user = CustomUserFactory()
        connected, _ = self._connect(user, b'http://evil.example.com')
        assert connected is False

    def test_allowed_origin_with_token_accepted(self):
        user = CustomUserFactory()
        allowed_origin = f'http://{settings.ALLOWED_HOSTS[0]}'.encode()
        connected, _ = self._connect(user, allowed_origin)
        assert connected is True

    def test_unroutable_path_is_rejected_not_500(self):
        from students.asgi import application

        allowed_origin = f'http://{settings.ALLOWED_HOSTS[0]}'.encode()
        communicator = WebsocketCommunicator(
            application,
            '/ws/chat/abc-def/',
            headers=[(b'origin', allowed_origin)],
        )

        async def scenario():
            try:
                return await communicator.connect()
            finally:
                await communicator.disconnect()

        connected, close_code = async_to_sync(scenario)()

        assert connected is False
        # 4404 is the application "not found" close code: the handshake is
        # rejected cleanly instead of URLRouter raising ValueError (HTTP 500).
        assert close_code == 4404


class TestReviewViewSetAuthorization:
    def _review(self):
        seller_user, seller = _seller()
        reviewer = CustomUserFactory()
        product = ProductFactory(student=seller)
        return ReviewFactory(product=product, reviewer=reviewer), reviewer, seller_user

    def test_author_can_update(self, client):
        review, reviewer, _ = self._review()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Updated'},
            content_type='application/json',
            **_auth(reviewer),
        )
        assert resp.status_code == 200
        review.refresh_from_db()
        assert review.comment == 'Updated'

    def test_author_can_delete(self, client):
        review, reviewer, _ = self._review()
        resp = client.delete(
            f'/api/marketplace/reviews/{review.pk}/', **_auth(reviewer)
        )
        assert resp.status_code == 204
        assert not Review.objects.filter(pk=review.pk).exists()

    def test_product_seller_cannot_update_review(self, client):
        review, _, seller_user = self._review()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Seller edit'},
            content_type='application/json',
            **_auth(seller_user),
        )
        assert resp.status_code == 403
        review.refresh_from_db()
        assert review.comment != 'Seller edit'

    def test_product_seller_cannot_delete_review(self, client):
        review, _, seller_user = self._review()
        resp = client.delete(
            f'/api/marketplace/reviews/{review.pk}/', **_auth(seller_user)
        )
        assert resp.status_code == 403
        assert Review.objects.filter(pk=review.pk).exists()

    def test_unrelated_user_gets_not_found(self, client):
        review, _, _ = self._review()
        outsider = CustomUserFactory()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Outsider edit'},
            content_type='application/json',
            **_auth(outsider),
        )
        assert resp.status_code == 404


class TestProductReviewFeed:
    """``/marketplace/products/<id>/reviews/`` lists that product's reviews."""

    def _url(self, product):
        return f'/api/marketplace/products/{product.id}/reviews/'

    def test_lists_the_product_reviews_publicly(self, client):
        product = ProductFactory()
        other = ProductFactory()
        review = ReviewFactory(product=product, reviewer=CustomUserFactory())
        ReviewFactory(product=other, reviewer=CustomUserFactory())

        resp = client.get(self._url(product))

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [review.id]

    def test_feed_is_paginated(self, client):
        product = ProductFactory()
        for _ in range(12):
            ReviewFactory(product=product, reviewer=CustomUserFactory())

        body = client.get(self._url(product)).json()

        assert body['count'] == 12
        assert len(body['results']) == 10
        assert body['next'] is not None

    def test_mutation_stays_author_only(self, client):
        product = ProductFactory()
        author = CustomUserFactory()
        review = ReviewFactory(product=product, reviewer=author)
        outsider = CustomUserFactory()

        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Not mine'},
            content_type='application/json',
            **_auth(outsider),
        )

        assert resp.status_code == 404


class TestSearchVisibilityAndValidation:
    def test_search_hides_inactive_and_draft_products(self, client):
        user = CustomUserFactory()
        ProductFactory(title='Widget Visible')
        ProductFactory(title='Widget Inactive', is_active=False)
        ProductFactory(title='Widget Draft', is_draft=True)

        resp = client.get(
            '/api/marketplace/search/', {'q': 'Widget'}, **_auth(user)
        )
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()['products']]
        assert titles == ['Widget Visible']

    def test_invalid_category_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'category': 'not-an-id'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_invalid_min_price_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'min_price': 'abc'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_invalid_max_price_returns_400(self, client):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'max_price': 'abc'}, **_auth(user)
        )
        assert resp.status_code == 400

    def test_valid_category_filter(self, client):
        user = CustomUserFactory()
        category = CategoryFactory()
        ProductFactory(title='In category', category=category)

        resp = client.get(
            '/api/marketplace/search/',
            {'category': str(category.id)},
            **_auth(user),
        )
        assert resp.status_code == 200
        assert [p['title'] for p in resp.json()['products']] == ['In category']


class TestRelatedProductsVisibility:
    def test_related_products_hide_inactive_and_draft(self, client):
        category = CategoryFactory()
        target = ProductFactory(category=category, title='Target')
        ProductFactory(category=category, title='Visible related')
        ProductFactory(category=category, title='Draft related', is_draft=True)
        ProductFactory(category=category, title='Inactive related', is_active=False)

        resp = client.get(f'/api/products/products/{target.slug}/')
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()['related_products']]
        assert 'Visible related' in titles
        assert 'Draft related' not in titles
        assert 'Inactive related' not in titles


class TestTextbookDuplicateIsbnResolution:
    ISBN = '9780000000099'

    def _listing(self, seller, **kwargs):
        return ProductFactory(student=seller, isbn=self.ISBN, **kwargs)

    def test_lookup_action_resolves_without_500(self, client):
        user, seller = _seller()
        self._listing(seller, title='First')
        self._listing(seller, title='Second')

        resp = client.get(
            f'/api/marketplace/textbooks/{self.ISBN}/lookup/', **_auth(user)
        )
        assert resp.status_code == 200

    def test_lookup_action_unknown_isbn_returns_404(self, client):
        user, _ = _seller()
        resp = client.get(
            '/api/marketplace/textbooks/9780000000000/lookup/', **_auth(user)
        )
        assert resp.status_code == 404

    def test_detail_read_with_duplicate_isbn_returns_a_visible_listing(self, client):
        user, seller = _seller()
        first = self._listing(seller, title='Visible one')
        second = self._listing(seller, title='Visible two')
        self._listing(seller, title='Draft one', is_draft=True)

        resp = client.get(f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(user))
        assert resp.status_code == 200
        assert resp.json()['id'] in {first.id, second.id}

    def test_detail_read_returns_newest_visible_listing(self, client):
        user, seller = _seller()
        self._listing(
            seller,
            title='Older',
            created_at=timezone.now() - timedelta(days=1),
        )
        newest = self._listing(seller, title='Newest', created_at=timezone.now())

        resp = client.get(f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(user))
        assert resp.status_code == 200
        assert resp.json()['id'] == newest.id

    def test_owner_patch_targets_own_listing(self, client):
        owner_user, owner = _seller()
        _, other = _seller()
        own = self._listing(owner, title='Mine')
        other_listing = self._listing(other, title='Theirs')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Mine updated'},
            content_type='application/json',
            **_auth(owner_user),
        )
        assert resp.status_code == 200
        own.refresh_from_db()
        other_listing.refresh_from_db()
        assert own.title == 'Mine updated'
        assert other_listing.title == 'Theirs'

    def test_owner_delete_targets_own_listing(self, client):
        owner_user, owner = _seller()
        _, other = _seller()
        own = self._listing(owner)
        other_listing = self._listing(other)

        resp = client.delete(
            f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(owner_user)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=own.pk).exists()
        assert Product.objects.filter(pk=other_listing.pk).exists()

    def test_seller_without_listing_gets_404(self, client):
        _, seller = _seller()
        outsider_user, _ = _seller()
        listing = self._listing(seller, title='Not theirs')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Hijacked'},
            content_type='application/json',
            **_auth(outsider_user),
        )
        assert resp.status_code == 404
        listing.refresh_from_db()
        assert listing.title == 'Not theirs'

    def test_owner_with_two_listings_same_isbn_gets_409(self, client):
        owner_user, owner = _seller()
        self._listing(owner, title='One')
        self._listing(owner, title='Two')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Ambiguous'},
            content_type='application/json',
            **_auth(owner_user),
        )
        assert resp.status_code == 409


class TestSearchNonFinitePrices:
    @pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity'])
    def test_min_price_must_be_finite(self, client, value):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'min_price': value}, **_auth(user)
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity'])
    def test_max_price_must_be_finite(self, client, value):
        user = CustomUserFactory()
        resp = client.get(
            '/api/marketplace/search/', {'max_price': value}, **_auth(user)
        )
        assert resp.status_code == 400


class TestRecommendationsVisibility:
    def test_recommendations_hide_inactive_and_draft(self, client):
        user = CustomUserFactory()
        category = CategoryFactory()
        purchased = ProductFactory(category=category)
        CartItemFactory(cart=CartFactory(user=user), product=purchased)
        ProductFactory(category=category, title='Visible recommendation')
        ProductFactory(category=category, title='Draft recommendation', is_draft=True)
        ProductFactory(category=category, title='Inactive recommendation', is_active=False)

        resp = client.get('/api/marketplace/recommendations/', **_auth(user))
        assert resp.status_code == 200
        titles = [p['title'] for p in resp.json()]
        assert 'Visible recommendation' in titles
        assert 'Draft recommendation' not in titles
        assert 'Inactive recommendation' not in titles


class TestTextbookAdminAccess:
    ISBN = '9780000000100'

    def _admin(self):
        # Admins do not get a Student profile from the post_save signal.
        return CustomUserFactory(user_type='admin')

    def test_admin_without_seller_profile_can_patch(self, client):
        admin = self._admin()
        _, seller = _seller()
        textbook = ProductFactory(student=seller, isbn=self.ISBN, title='Before')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Admin edited'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.title == 'Admin edited'

    def test_admin_without_seller_profile_can_delete(self, client):
        admin = self._admin()
        _, seller = _seller()
        textbook = ProductFactory(student=seller, isbn=self.ISBN)

        resp = client.delete(
            f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(admin)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=textbook.pk).exists()

    def test_admin_can_create_for_a_named_seller(self, client):
        admin = self._admin()
        _, seller = _seller()

        resp = client.post(
            '/api/marketplace/textbooks/',
            {'title': 'Admin created', 'price': '12.50', 'student': seller.id},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 201
        created = Product.objects.get(pk=resp.json()['id'])
        assert created.student_id == seller.id

    def test_admin_create_without_seller_returns_400(self, client):
        admin = self._admin()

        resp = client.post(
            '/api/marketplace/textbooks/',
            {'title': 'No seller', 'price': '12.50'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 400

    def test_admin_patch_ambiguous_isbn_returns_409(self, client):
        admin = self._admin()
        _, seller_a = _seller()
        _, seller_b = _seller()
        ProductFactory(student=seller_a, isbn=self.ISBN)
        ProductFactory(student=seller_b, isbn=self.ISBN)

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Ambiguous'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 409


class TestTextbookCreate:
    """Textbook metadata must persist and the listing must be searchable."""

    def test_create_persists_textbook_fields_and_appears_in_search(self, jwt_client_factory):
        user = CustomUserFactory(user_type='student')
        client = jwt_client_factory(user)
        payload = {
            'title': 'Organic Chemistry',
            'description': 'Second edition, good condition',
            'price': '42.50',
            'condition': 'good',
            'isbn': '9780000000123',
            'author': 'Clayden',
            'edition': '2nd',
            'course_code': 'CHEM201',
            'subject': 'Chemistry',
            'exchange_option': 'both',
        }

        resp = client.post(
            '/api/marketplace/textbooks/',
            payload,
            content_type='application/json',
        )

        assert resp.status_code == 201
        created = resp.json()
        for field, value in payload.items():
            assert created[field] == value, field
        assert created['isbn'] == '9780000000123'

        search = client.get(
            '/api/marketplace/textbooks/search/', {'search': 'Organic Chemistry'}
        )
        assert [row['id'] for row in search.json()['results']] == [created['id']]
