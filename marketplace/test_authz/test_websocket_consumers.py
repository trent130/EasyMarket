import json

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator

from chat.models import Conversation
from tests.factories import (
    CustomUserFactory,
)

from .helpers import (
    _chat_path,
    _marketplace_path,
    _token,
    _ws_app,
)

pytestmark = pytest.mark.django_db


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
