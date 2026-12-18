from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from tests.factories import (
    CustomUserFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestTransactionModel:
    def test_str(self):
        txn = TransactionFactory()
        assert str(txn) == f"{txn.reference} - {txn.amount}"

    def test_pending_default(self):
        txn = TransactionFactory()
        assert txn.status == 'pending'

    def test_unique_transaction_id(self):
        TransactionFactory(transaction_id="UNIQUE001")
        with pytest.raises(Exception):
            TransactionFactory(transaction_id="UNIQUE001")

    def test_reference_is_not_unique_so_an_order_can_retry(self):
        # A retry for the same order reuses the Order-<id> reference.
        TransactionFactory(reference="REF001")
        second = TransactionFactory(reference="REF001")
        assert second.reference == "REF001"

    def test_unique_checkout_request_id(self):
        TransactionFactory(checkout_request_id="CR001")
        with pytest.raises(Exception):
            TransactionFactory(checkout_request_id="CR001")

    def test_negative_amount_rejected(self):
        user = CustomUserFactory()
        txn = TransactionFactory.build(amount=Decimal("-100.00"), user=user)
        with pytest.raises(ValidationError) as exc:
            txn.full_clean()
        assert 'amount' in exc.value.error_dict

    def test_zero_amount_rejected(self):
        user = CustomUserFactory()
        txn = TransactionFactory.build(amount=Decimal("0.00"), user=user)
        with pytest.raises(ValidationError) as exc:
            txn.full_clean()
        assert 'amount' in exc.value.error_dict

class TestPaymentEvidence:
    """Payment and refund evidence is append-only for the app, editable only for admins."""

    def test_refund_is_editable_in_django_admin(self):
        from django.contrib import admin

        from orders.models import Refund

        assert Refund in admin.site._registry

    def test_transaction_evidence_cannot_be_modified_or_deleted(self, client, jwt_client_factory):
        user = CustomUserFactory()
        transaction = TransactionFactory(user=user)
        original = {
            'amount': transaction.amount,
            'status': transaction.status,
            'payment_method': transaction.payment_method,
            'phone_number': transaction.phone_number,
            'reference': transaction.reference,
            'checkout_request_id': transaction.checkout_request_id,
            'description': transaction.description,
        }
        url = f'/api/payment/transactions/{transaction.transaction_id}/'

        patch_response = jwt_client_factory(user).patch(
            url,
            {
                'amount': '999.99',
                'status': 'completed',
                'payment_method': 'CASH',
                'phone_number': '254711111111',
                'reference': 'changed-reference',
                'checkout_request_id': 'changed-checkout',
                'description': 'changed-description',
            },
            content_type='application/json',
        )
        delete_response = jwt_client_factory(user).delete(
            url,
        )

        assert patch_response.status_code == 405
        assert delete_response.status_code == 405
        transaction.refresh_from_db()
        for field, value in original.items():
            assert getattr(transaction, field) == value
