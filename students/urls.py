import re
from pathlib import Path

from django.conf import settings
from django.contrib import admin
from django.http import Http404
from django.urls import include, path, re_path
from django.views.static import serve

from users.admin_login import admin_login
from users.middlewares import two_factor_session

from .views import healthz

# Only the public part of MEDIA_ROOT is ever served, and only in DEBUG.
_media_url_prefix = re.escape(settings.MEDIA_URL.lstrip('/'))
_private_media_prefix = settings.MEDIA_PRIVATE_PREFIX.strip('/')


def serve_media(request, path):
    """Serve public media in DEBUG only, never the private prefix."""
    if not settings.DEBUG:
        raise Http404
    # Decide on the canonical absolute path: a leading `..` can point back
    # inside MEDIA_ROOT (e.g. /media/../media/private/secret.pdf), so checking
    # the raw relative path is not enough.
    media_root = Path(settings.MEDIA_ROOT).resolve()
    private_root = (media_root / _private_media_prefix).resolve()
    try:
        resolved = (media_root / path).resolve()
    except (OSError, ValueError):
        raise Http404
    if not resolved.is_relative_to(media_root) or resolved.is_relative_to(
        private_root
    ):
        raise Http404
    # Hand serve() the path derived from the resolved location, never the raw
    # request path, so it cannot re-interpret `..` segments.
    response = serve(
        request,
        resolved.relative_to(media_root).as_posix(),
        document_root=settings.MEDIA_ROOT,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    return response


urlpatterns = [
    re_path(r'^healthz/?$', healthz),
    re_path(
        rf'^{_media_url_prefix}(?!{re.escape(_private_media_prefix)}/)(?P<path>.*)$',
        serve_media,
    ),
    # Must precede admin.site.urls so the lockout-protected view wins.
    path('admin/login/', admin_login),
    path('admin/', admin.site.urls),
    path('2fa/challenge/', two_factor_session.challenge, name='session_2fa_challenge'),
    path('api/', include('staticpages.urls')),
    path('api/marketplace/', include('marketplace.urls')),
    path('api/products/', include('products.urls', namespace='products')),
    path('api/orders/', include('orders.urls')),
    path('api/payment/', include('payment.urls')),
    path('api/admin/', include('adminapp.urls')),
    path('api/users/', include('users.urls')),
    path('api/chat/', include('chat.urls')),
    path('api/calendar/', include('events.urls')),
]
