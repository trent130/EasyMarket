from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse


def healthz(request):
    """Readiness probe: the database and the cache must both answer.

    Unauthenticated on purpose, and exempt from the HTTPS redirect
    (SECURE_REDIRECT_EXEMPT) so a container healthcheck can reach it over
    plain HTTP on the internal network.
    """
    checks = {'database': 'ok', 'cache': 'ok'}
    healthy = True

    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception:
        checks['database'] = 'error'
        healthy = False

    try:
        cache.set('healthz', 'ok', 5)
        if cache.get('healthz') != 'ok':
            raise RuntimeError('cache round-trip failed')
    except Exception:
        checks['cache'] = 'error'
        healthy = False

    return JsonResponse(
        {'status': 'ok' if healthy else 'error', **checks},
        status=200 if healthy else 503,
    )
