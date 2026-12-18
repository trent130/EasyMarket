
import pytest
from asgiref.sync import async_to_sync
from channels.security.websocket import AllowedHostsOriginValidator
from channels.testing import WebsocketCommunicator
from django.conf import settings

from students.authentication import JWTAuthMiddleware
from tests.factories import (
    CustomUserFactory,
)

from .helpers import (
    _marketplace_path,
    _token,
    _token_with,
    _ws_app,
)

pytestmark = pytest.mark.django_db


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
