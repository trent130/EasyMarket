# routing.py
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator
from django.urls import re_path

from students.authentication import JWTAuthMiddleware

from . import consumers

# WebSocket URL patterns
websocket_urlpatterns = [
    re_path(r'^ws/?$', consumers.MarketplaceConsumer.as_asgi()),
    re_path(r'^ws/marketplace/?$', consumers.MarketplaceConsumer.as_asgi()),
    re_path(r'^ws/chat/(?P<room_name>\w+)/?$', consumers.ChatConsumer.as_asgi()),
    # Catch-all: an unroutable path must be rejected, not raise ValueError
    # (which the ASGI server reports as an HTTP 500 handshake). Must stay last.
    re_path(r'^.*$', consumers.RejectConsumer.as_asgi()),
]

application = ProtocolTypeRouter({
    'websocket': AllowedHostsOriginValidator(
        JWTAuthMiddleware(
            URLRouter(
                websocket_urlpatterns
            )
        )
    ),
})
