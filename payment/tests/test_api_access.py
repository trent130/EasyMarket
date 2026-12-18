
import pytest

from tests.factories import (
    CustomUserFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestPaymentAPI:

    def test_list_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/")
        assert resp.status_code == 401

    def test_list_authenticated(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        resp = client.get(
            "/api/payment/transactions/",
        )
        assert resp.status_code == 200

    def test_history_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/history/")
        assert resp.status_code == 401

    def test_history_authenticated(self, client, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)
        resp = client.get(
            "/api/payment/transactions/history/",
        )
        assert resp.status_code == 200

    def test_receipt_requires_auth(self, client):
        resp = client.get("/api/payment/transactions/1/receipt/")
        assert resp.status_code == 401

    def test_receipt_exposes_the_serializer_contract(self, client, jwt_client_factory):
        user = CustomUserFactory()
        transaction = TransactionFactory(user=user, status='completed')

        response = jwt_client_factory(user).get(
            f'/api/payment/transactions/{transaction.transaction_id}/receipt/',
        )

        assert response.status_code == 200
        assert response.data['transaction_id'] == transaction.transaction_id
        assert response.data['status'] == 'completed'
        assert response.data['customer_name'] == user.full_name
        assert response.data['payment_method_details']['type'] == 'M-Pesa'
