
import pytest

from orders.models import Order, Refund
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
)

pytestmark = pytest.mark.django_db


class TestOrderActions:
    def test_stats_counts_only_my_orders_by_status(self, jwt_client_factory):
        user = CustomUserFactory()
        OrderFactory(user=user, status='pending')
        OrderFactory(user=user, status='pending')
        OrderFactory(user=user, status='shipped')
        OrderFactory()  # another user's order must not be counted
        client = jwt_client_factory(user)

        resp = client.get('/api/orders/orders/stats/')

        assert resp.status_code == 200
        data = resp.json()
        assert data['total'] == 3
        assert data['pending'] == 2
        assert data['shipped'] == 1
        assert data['delivered'] == 0

    def test_history_returns_only_my_orders(self, jwt_client_factory):
        user = CustomUserFactory()
        mine = OrderFactory(user=user)
        OrderFactory()
        client = jwt_client_factory(user)

        resp = client.get('/api/orders/orders/history/')

        assert resp.status_code == 200
        rows = resp.json()['results']
        assert [row['id'] for row in rows] == [mine.id]

    def test_invoice_requires_a_paid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=False)

        resp = jwt_client_factory(user).get(f'/api/orders/orders/{order.id}/invoice/')

        assert resp.status_code == 400
        assert 'unpaid' in resp.json()['error'].lower()

    def test_invoice_returns_pdf_for_a_paid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True)

        resp = jwt_client_factory(user).get(f'/api/orders/orders/{order.id}/invoice/')

        assert resp.status_code == 200
        assert resp['Content-Type'] == 'application/pdf'
        assert resp.content == b'PDF content'
        assert f'invoice_{order.id}.pdf' in resp['Content-Disposition']

    def test_payment_status_reports_the_order_state(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, payment_status=True, payment_method='MPESA')

        resp = jwt_client_factory(user).get(
            f'/api/orders/orders/{order.id}/payment_status/'
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['payment_status'] is True
        assert data['is_paid'] is True
        assert data['payment_method'] == 'MPESA'

    def test_request_refund_creates_a_refund_for_a_delivered_paid_order(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Broken item'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert Refund.objects.filter(order=order, reason='Broken item').exists()

    def test_request_refund_requires_a_reason(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert not Refund.objects.filter(order=order).exists()

    def test_request_refund_rejected_for_an_unpaid_order(self, jwt_client_factory):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=False)

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Broken item'},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert not Refund.objects.filter(order=order).exists()

    def test_second_request_refund_returns_the_existing_refund(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)
        client = jwt_client_factory(user)
        url = f'/api/orders/orders/{order.id}/request_refund/'

        first = client.post(
            url, {'reason': 'Broken item'}, content_type='application/json'
        )
        second = client.post(
            url, {'reason': 'Broken item again'}, content_type='application/json'
        )

        assert first.status_code == 200
        assert first.json()['created'] is True
        assert second.status_code == 200
        assert second.json()['created'] is False
        assert second.json()['refund_id'] == first.json()['refund_id']
        assert second.json()['status'] == 'Refund already open.'
        assert Refund.objects.filter(order=order).count() == 1
        assert Refund.objects.get(order=order).reason == 'Broken item'

    def test_request_refund_handles_a_lost_insert_race(
        self, jwt_client_factory, monkeypatch
    ):
        user = CustomUserFactory()
        order = OrderFactory(user=user, status='delivered', payment_status=True)
        winner = Refund.objects.create(order=order, reason='Winner')
        real_open = Order.open_refund_request
        stale_reads = []

        def stale_then_real(self):
            # Both pre-checks (view and model) ran before the winner
            # committed; after the failed insert the reads see it again.
            if len(stale_reads) < 2:
                stale_reads.append(self.pk)
                return None
            return real_open(self)

        monkeypatch.setattr(Order, 'open_refund_request', stale_then_real)
        monkeypatch.setattr(
            Order, 'can_request_refund', property(lambda self: True)
        )

        resp = jwt_client_factory(user).post(
            f'/api/orders/orders/{order.id}/request_refund/',
            {'reason': 'Loser'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['created'] is False
        assert resp.json()['refund_id'] == winner.id
        assert Refund.objects.filter(order=order).count() == 1
