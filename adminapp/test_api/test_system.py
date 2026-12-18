"""API behaviour of the admin dashboard endpoints."""
import json
from pathlib import Path

import pytest

from adminapp.models import AuditLog, SystemSettings
from products.models import Product
from tests.factories import (
    ProductFactory,
)

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


class TestSystemSettingsAPI:
    def test_get_creates_the_singleton_and_put_updates_it(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/settings/')
        assert resp.status_code == 200
        assert SystemSettings.objects.count() == 1

        resp = admin_client.put(
            f'{ADMIN}/settings/', {'site_name': 'Renamed', 'max_file_size': 1024}, format='json'
        )
        assert resp.status_code == 200
        assert resp.json()['site_name'] == 'Renamed'
        assert SystemSettings.objects.get().max_file_size == 1024

    def test_invalid_update_is_400(self, admin_client):
        resp = admin_client.put(f'{ADMIN}/settings/', {'max_file_size': 'lots'}, format='json')

        assert resp.status_code == 400
        assert 'max_file_size' in resp.json()


class TestAuditLogsAPI:
    def test_list_filters_by_user_action_and_dates(self, admin_client, admin_user):
        AuditLog.objects.create(user=admin_user, action='update', model_name='X', object_id='1')
        AuditLog.objects.create(user=admin_user, action='delete', model_name='Y', object_id='2')

        assert admin_client.get(f'{ADMIN}/audit-logs/', {'action': 'delete'}).json()['total'] == 1
        assert admin_client.get(f'{ADMIN}/audit-logs/', {'user_id': admin_user.id}).json()['total'] == 2
        assert admin_client.get(
            f'{ADMIN}/audit-logs/', {'start_date': '2000-01-01', 'end_date': '2999-01-01'}
        ).json()['total'] == 2


class TestSystemAPI:
    def test_system_health_reports_each_section(self, admin_client):
        resp = admin_client.get(f'{ADMIN}/system/health/')

        assert resp.status_code == 200
        body = resp.json()
        assert body['database_status'] == 'healthy'
        assert body['cache_status'] == 'healthy'
        assert 'total' in body['storage_usage']
        assert 'total' in body['memory_usage']
        assert body['active_users'] == 0

    def test_system_health_reports_cache_failure(self, admin_client, monkeypatch):
        class _BrokenCache:
            def set(self, *args, **kwargs):
                raise RuntimeError('cache down')

        monkeypatch.setattr('adminapp.views.system.cache', _BrokenCache())

        resp = admin_client.get(f'{ADMIN}/system/health/')

        assert resp.status_code == 200
        assert resp.json()['cache_status'] == 'error'

    def test_backup_and_restore_are_audited(self, admin_client):
        resp = admin_client.post(f'{ADMIN}/system/backup/', {}, format='json')
        assert resp.status_code == 200
        backup_id = resp.json()['backup_id']

        resp = admin_client.post(f'{ADMIN}/system/restore/{backup_id}/', {}, format='json')

        assert resp.status_code == 200
        assert AuditLog.objects.filter(object_id=backup_id).count() == 2

    def test_backup_writes_a_real_dump_under_private_media(self, admin_client, settings):
        product = ProductFactory(title='Backup probe')

        resp = admin_client.post(f'{ADMIN}/system/backup/', {}, format='json')

        assert resp.status_code == 200
        body = resp.json()
        path = (
            Path(settings.MEDIA_ROOT)
            / settings.MEDIA_PRIVATE_PREFIX
            / 'backups'
            / f"{body['backup_id']}.json"
        )
        assert path.is_file()
        assert body['size'] == path.stat().st_size
        records = json.loads(path.read_text(encoding='utf-8'))
        assert any(
            record['model'] == 'products.product' and record['pk'] == product.pk
            for record in records
        )

    def test_restore_recovers_deleted_data(self, admin_client):
        product = ProductFactory(title='Restore probe')
        backup_id = admin_client.post(
            f'{ADMIN}/system/backup/', {}, format='json'
        ).json()['backup_id']
        Product.objects.filter(pk=product.pk).delete()

        resp = admin_client.post(
            f'{ADMIN}/system/restore/{backup_id}/', {}, format='json'
        )

        assert resp.status_code == 200
        assert Product.objects.filter(pk=product.pk, title='Restore probe').exists()

    @pytest.mark.parametrize('backup_id', ['does_not_exist', '..'])
    def test_restore_rejects_unknown_or_unsafe_ids(self, admin_client, backup_id):
        resp = admin_client.post(
            f'{ADMIN}/system/restore/{backup_id}/', {}, format='json'
        )

        assert resp.status_code == 404
