from decimal import Decimal

import pytest

from payment import utils as payment_utils

pytestmark = pytest.mark.django_db


def test_validate_phone_number_invalid_country():
    valid, _ = payment_utils.validate_phone_number("+15551234567")
    assert valid is False


def test_validate_phone_number_wrong_length():
    valid, _ = payment_utils.validate_phone_number("+25470000000")
    assert valid is False


def test_validate_payment_amount_invalid_method():
    valid, msg = payment_utils.validate_payment_amount(Decimal("100.00"), "BITCOIN")
    assert valid is False
    assert "Invalid" in msg


def test_format_currency_default():
    result = payment_utils.format_currency(Decimal("0"))
    assert "0.00" in result


def test_generate_transaction_id_contains_txn():
    txn_id = payment_utils.generate_transaction_id()
    assert "TXN" in txn_id

class TestPaymentUtils:
    def test_generate_transaction_id_format(self):
        txn_id = payment_utils.generate_transaction_id()
        assert txn_id.startswith("TXN")
        assert len(txn_id) > 10

    def test_validate_phone_number_valid(self):
        valid, cleaned = payment_utils.validate_phone_number("+254700000000")
        assert valid is True
        assert cleaned == "254700000000"

    def test_validate_phone_number_invalid(self):
        valid, _ = payment_utils.validate_phone_number("123")
        assert valid is False

    def test_validate_payment_amount_mpesa_valid(self):
        valid, _ = payment_utils.validate_payment_amount(Decimal("100.00"), "mpesa")
        assert valid is True

    def test_format_currency(self):
        result = payment_utils.format_currency(Decimal("1234.50"))
        assert "1,234.50" in result
        assert "KES" in result

    def test_calculate_transaction_fee_default(self):
        fee = payment_utils.calculate_transaction_fee(Decimal("1000.00"), "CASH")
        assert fee == Decimal("0.00")
