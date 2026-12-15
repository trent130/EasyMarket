"""WebSocket consumers for the marketplace.

Wire contract (server -> client):
    {"type": "PRODUCT_UPDATE", "payload": {"products": [...]}}
    {"type": "CHAT_MESSAGE", "payload": {...}}
    {"type": "HEARTBEAT_ACK"}

Client -> server:
    {"type": "HEARTBEAT"}
    {"type": "BATCH", "payload": [...]}
    {"type": "CHAT_MESSAGE", "payload": {"message": "..."}}
    Legacy chat clients may still send {"message": "..."}.
"""

import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth.models import AnonymousUser

CLOSE_UNAUTHORIZED = 4403


class BaseConsumer(AsyncWebsocketConsumer):
    """Base consumer with common functionality"""

    async def connect(self):
        self.user = self.scope.get('user', AnonymousUser())
        if not self.user.is_authenticated:
            await self.close(code=CLOSE_UNAUTHORIZED)
            return False
        await self.accept_connection()
        return True

    async def accept_connection(self):
        """Accept the handshake, echoing the negotiated token subprotocol."""
        subprotocol = self.scope.get('ws_token_subprotocol')
        if subprotocol:
            await self.accept(subprotocol=subprotocol)
        else:
            await self.accept()

    async def disconnect(self, close_code):
        # Clean up logic here
        pass

    async def receive(self, text_data=None, bytes_data=None):
        if bytes_data is not None:
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Binary frames are not supported'},
            })
            return
        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Invalid JSON format'},
            })
            return
        if not isinstance(data, dict):
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Message must be a JSON object'},
            })
            return
        await self.process_message(data)

    async def process_message(self, data):
        """Override this method in child classes"""
        pass

    async def send_json(self, data):
        await self.send(text_data=json.dumps(data))


class RejectConsumer(AsyncWebsocketConsumer):
    """Reject a WebSocket handshake that matched no route.

    Without a catch-all, channels' URLRouter raises ValueError("No route
    found"), which the ASGI server turns into an HTTP 500 during the
    handshake. Closing before accept rejects the handshake cleanly instead;
    4404 is the application "not found" close code.
    """

    async def connect(self):
        await self.close(code=4404)


class MarketplaceConsumer(BaseConsumer):
    """Consumer for marketplace real-time updates"""

    room_group_name = 'marketplace_updates'

    async def connect(self):
        connected = await super().connect()
        if not connected:
            return
        self._group_joined = True
        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )

    async def disconnect(self, close_code):
        if getattr(self, '_group_joined', False):
            await self.channel_layer.group_discard(
                self.room_group_name,
                self.channel_name
            )

    async def process_message(self, data):
        message_type = data.get('type')

        if message_type == 'HEARTBEAT':
            await self.send_json({'type': 'HEARTBEAT_ACK'})
        elif message_type == 'BATCH':
            payload = data.get('payload')
            if not isinstance(payload, list):
                await self.send_json({
                    'type': 'ERROR',
                    'payload': {'detail': 'BATCH payload must be a list'},
                })
                return
            await self.send_json({
                'type': 'BATCH_ACK',
                'payload': {'count': len(payload)},
            })
        else:
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Unsupported message type'},
            })

    async def product_update(self, event):
        """Send a server-side product update to WebSocket clients."""
        await self.send_json({
            'type': 'PRODUCT_UPDATE',
            'payload': event.get('payload', {}),
        })


class ChatConsumer(BaseConsumer):
    """Consumer for per-conversation real-time chat."""

    async def connect(self):
        self.user = self.scope.get('user', AnonymousUser())
        # room_name is expected to be the conversation ID
        self.conversation_id = self.scope['url_route']['kwargs']['room_name']
        self.room_group_name = f'chat_{self.conversation_id}'

        if not self.user.is_authenticated:
            await self.close(code=CLOSE_UNAUTHORIZED)
            return
        if not await self.is_participant():
            await self.close(code=CLOSE_UNAUTHORIZED)
            return

        await self.accept_connection()
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        self._group_joined = True

    async def disconnect(self, close_code):
        if getattr(self, '_group_joined', False):
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    @database_sync_to_async
    def is_participant(self):
        from chat.models import Conversation
        try:
            return Conversation.objects.filter(
                id=self.conversation_id,
                participants=self.user,
            ).exists()
        except (TypeError, ValueError):
            return False

    async def process_message(self, data):
        message_type = data.get('type')
        if message_type == 'HEARTBEAT':
            await self.send_json({'type': 'HEARTBEAT_ACK'})
            return
        if message_type not in (None, 'CHAT_MESSAGE'):
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Unsupported message type'},
            })
            return

        payload = data.get('payload')
        if isinstance(payload, dict):
            content = payload.get('message', '')
        else:
            # Backwards compatibility with the legacy {"message": ...} shape.
            content = data.get('message', '')
        if not isinstance(content, str):
            await self.send_json({
                'type': 'ERROR',
                'payload': {'detail': 'Message content must be a string'},
            })
            return
        if not content.strip():
            return

        message = await self.save_message(content.strip())
        if not message:
            return

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                'type': 'chat_message',
                'message_id': message['id'],
                'content': message['content'],
                'sender_id': message['sender_id'],
                'username': self.user.username,
                'created_at': message['created_at'],
            }
        )

    async def chat_message(self, event):
        await self.send_json({
            'type': 'CHAT_MESSAGE',
            'payload': {
                'id': event['message_id'],
                'content': event['content'],
                'sender_id': event['sender_id'],
                'username': event['username'],
                'created_at': event['created_at'],
            },
        })

    @database_sync_to_async
    def save_message(self, content):
        from chat.models import Conversation, Message
        try:
            conversation = Conversation.objects.get(
                id=self.conversation_id,
                participants=self.user
            )
            msg = Message.objects.create(
                conversation=conversation,
                sender=self.user,
                content=content,
            )
            Conversation.objects.filter(pk=conversation.pk).update(updated_at=msg.created_at)
            return {
                'id': msg.id,
                'content': msg.content,
                'sender_id': str(self.user.id),
                'created_at': msg.created_at.isoformat(),
            }
        except Conversation.DoesNotExist:
            return None
