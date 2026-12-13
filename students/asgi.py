"""
ASGI config for students project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/asgi/
"""
import os
from urllib.parse import urlparse

import django

# Set Django settings module
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'students.settings')

# Initialize Django - this must happen before importing any models or components
# that depend on the app registry
django.setup()

# Now import components that require Django to be set up
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
from django.conf import settings
from django.core.asgi import get_asgi_application

from marketplace.routing import websocket_urlpatterns
from students.authentication import JWTAuthMiddleware


def allowed_ws_origins():
    """Origins accepted for WebSocket handshakes.

    ``ALLOWED_HOSTS`` covers clients talking to the API host; split-domain
    deployments serve the frontend elsewhere, so the parsed ``FRONTEND_URL``
    origin is accepted too. ``OriginValidator`` rejects everything else.
    """
    hosts = settings.ALLOWED_HOSTS
    if settings.DEBUG and not hosts:
        hosts = ['localhost', '127.0.0.1', '[::1]']
    origins = list(hosts)
    frontend_url = urlparse(getattr(settings, 'FRONTEND_URL', '') or '')
    if frontend_url.scheme and frontend_url.netloc:
        origins.append(f'{frontend_url.scheme}://{frontend_url.netloc}')
    return origins


def AllowedHostsAndFrontendOriginValidator(application):
    """``AllowedHostsOriginValidator`` that also accepts the frontend origin."""
    return OriginValidator(application, allowed_ws_origins())


application = ProtocolTypeRouter({
    "http": get_asgi_application(),
    "websocket": AllowedHostsAndFrontendOriginValidator(
        JWTAuthMiddleware(
            URLRouter(
                websocket_urlpatterns
            )
        )
    ),
})
# running using daphne: daphne -p 8000 students.asgi:application
