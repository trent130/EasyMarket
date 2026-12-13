"""DRF exception handling for auth-critical infrastructure failures."""
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from users.utils.security_cache import AuthBackendUnavailable

UNAVAILABLE_MESSAGE = 'Authentication is temporarily unavailable. Try again later.'


def api_exception_handler(exc, context):
    """Map auth cache outages to a clear 503 instead of an unhandled 500."""
    if isinstance(exc, AuthBackendUnavailable):
        return Response(
            {'error': UNAVAILABLE_MESSAGE},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return exception_handler(exc, context)
