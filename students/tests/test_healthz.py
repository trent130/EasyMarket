"""The container readiness probe (GET /healthz)."""
import pytest

pytestmark = pytest.mark.django_db


class _BrokenCache:
    def set(self, *args, **kwargs):
        raise RuntimeError('cache down')

    def get(self, key):
        raise RuntimeError('cache down')


class _BrokenConnection:
    def cursor(self):
        raise RuntimeError('database down')


def test_healthz_reports_ok(client):
    response = client.get('/healthz')

    assert response.status_code == 200
    assert response.json() == {'status': 'ok', 'database': 'ok', 'cache': 'ok'}


def test_healthz_reports_database_failure(client, monkeypatch):
    monkeypatch.setattr('students.views.connection', _BrokenConnection())

    response = client.get('/healthz')

    assert response.status_code == 503
    assert response.json() == {'status': 'error', 'database': 'error', 'cache': 'ok'}


def test_healthz_reports_cache_failure(client, monkeypatch):
    monkeypatch.setattr('students.views.cache', _BrokenCache())

    response = client.get('/healthz')

    assert response.status_code == 503
    assert response.json() == {'status': 'error', 'database': 'ok', 'cache': 'error'}


def test_healthz_is_exempt_from_https_redirect(client, settings):
    settings.SECURE_SSL_REDIRECT = True

    response = client.get('/healthz', secure=False)

    assert response.status_code == 200
