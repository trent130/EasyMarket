"""API behaviour of the admin dashboard endpoints."""

import pytest

from .helpers import _ids, _report, _verification

pytestmark = pytest.mark.django_db

ADMIN = '/api/admin'


class TestVerificationsAPI:
    def test_list_filters_by_status(self, admin_client):
        pending = _verification()
        _verification(status='approved')

        resp = admin_client.get(f'{ADMIN}/verifications/', {'status': 'pending'})

        assert _ids(resp) == [pending.id]
        assert resp.json()['results'][0]['document_file'].endswith(
            f'/api/admin/verifications/{pending.id}/document/'
        )

    def test_handle_approves_and_rejects(self, admin_client, admin_user):
        first = _verification()
        resp = admin_client.post(
            f'{ADMIN}/verifications/{first.id}/approve/', {'reason': 'ok'}, format='json'
        )
        assert resp.status_code == 200
        first.refresh_from_db()
        assert first.status == 'approved'
        assert first.admin_notes == 'ok'
        assert first.reviewed_by == admin_user
        assert first.reviewed_at is not None

        second = _verification()
        resp = admin_client.post(
            f'{ADMIN}/verifications/{second.id}/reject/', {'reason': 'blurry'}, format='json'
        )
        second.refresh_from_db()
        assert second.status == 'rejected'

    def test_unknown_action_is_rejected(self, admin_client):
        request_obj = _verification()

        resp = admin_client.post(
            f'{ADMIN}/verifications/{request_obj.id}/bogus/', {}, format='json'
        )

        assert resp.status_code == 400
        request_obj.refresh_from_db()
        assert request_obj.status == 'pending'


class TestReportsAPI:
    def test_list_filters_by_type_and_status(self, admin_client):
        product_report = _report(report_type='product')
        user_report = _report(report_type='user', status='resolved')

        assert _ids(admin_client.get(f'{ADMIN}/reports/', {'type': 'product'})) == [product_report.id]
        assert _ids(admin_client.get(f'{ADMIN}/reports/', {'status': 'resolved'})) == [user_report.id]

    def test_handle_resolves_and_dismisses(self, admin_client, admin_user):
        report = _report()
        resp = admin_client.post(
            f'{ADMIN}/reports/{report.id}/resolve/', {'notes': 'handled'}, format='json'
        )
        assert resp.status_code == 200
        report.refresh_from_db()
        assert report.status == 'resolved'
        assert report.admin_notes == 'handled'
        assert report.handled_by == admin_user
        assert report.resolved_at is not None

        other = _report()
        admin_client.post(f'{ADMIN}/reports/{other.id}/dismiss/', {}, format='json')
        other.refresh_from_db()
        assert other.status == 'dismissed'

    def test_unknown_action_is_rejected(self, admin_client):
        report = _report()

        resp = admin_client.post(f'{ADMIN}/reports/{report.id}/bogus/', {}, format='json')

        assert resp.status_code == 400
        report.refresh_from_db()
        assert report.status == 'pending'
