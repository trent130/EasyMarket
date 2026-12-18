
from channels.routing import URLRouter
from rest_framework_simplejwt.tokens import AccessToken

from marketplace.routing import websocket_urlpatterns
from students.authentication import JWTAuthMiddleware
from tests.factories import (
    CustomUserFactory,
)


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
