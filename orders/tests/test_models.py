from decimal import Decimal

import pytest
from django.db import IntegrityError
from django.db import transaction as db_transaction

from orders.models import Order, Refund
from products.models import Product
from tests.factories import (
    CustomUserFactory,
    OrderFactory,
    OrderItemFactory,
    ProductFactory,
    ShippingAddressFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db


class TestOrderModel:
    def test_is_paid_true(self):
        order = OrderFactory(payment_status=True)
        assert order.is_paid is True

    def test_is_paid_false(self):
        order = OrderFactory(payment_status=False)
        assert order.is_paid is False

    def test_str(self):
        order = OrderFactory()
        assert str(order) == f"Order #{order.id} — {order.user.username}"

    def test_negative_total_rejected(self):
        order = OrderFactory.build(total_amount=Decimal("-50.00"))
        with pytest.raises(Exception):
            order.full_clean()

    def test_can_request_refund_delivered_and_paid(self):
        order = OrderFactory(status='delivered', payment_status=True)
        assert order.can_request_refund is True

    def test_cannot_request_refund_unpaid(self):
        order = OrderFactory(status='delivered', payment_status=False)
        assert order.can_request_refund is False

    def test_cannot_request_refund_wrong_status(self):
        order = OrderFactory(status='pending', payment_status=True)
        assert order.can_request_refund is False

    def test_cannot_request_refund_canceled(self):
        order = OrderFactory(status='canceled', payment_status=True)
        assert order.can_request_refund is False

    def test_cannot_request_refund_while_a_refund_is_open(self):
        order = OrderFactory(status='delivered', payment_status=True)
        Refund.objects.create(order=order, reason='Defective item')
        assert order.can_request_refund is False

    def test_cannot_request_refund_after_the_refund_completed(self):
        order = OrderFactory(status='delivered', payment_status=True)
        TransactionFactory(user=order.user, order=order, status='refunded')
        assert order.can_request_refund is False

    def test_can_request_refund_after_a_rejected_refund(self):
        order = OrderFactory(status='delivered', payment_status=True)
        Refund.objects.create(
            order=order, reason='Defective item', status='rejected'
        )
        assert order.can_request_refund is True

    def test_create_refund_request(self):
        order = OrderFactory(status='delivered', payment_status=True)
        refund = order.create_refund_request(reason="Defective item")
        assert refund.order == order
        assert refund.reason == "Defective item"
        assert refund.status == 'pending'

    def test_generate_invoice_returns_bytes(self):
        order = OrderFactory()
        OrderItemFactory(order=order, quantity=2, price=Decimal("50.00"))
        invoice = order.generate_invoice()
        assert isinstance(invoice, bytes)
        assert len(invoice) > 0

    def test_generate_invoice_with_order_items(self):
        order = OrderFactory(total_amount=Decimal("150.00"))
        OrderItemFactory(order=order, quantity=1, price=Decimal("100.00"))
        OrderItemFactory(order=order, quantity=1, price=Decimal("50.00"))
        invoice = order.generate_invoice()
        assert isinstance(invoice, bytes)


class TestStockReservation:
    def test_release_is_idempotent_and_cannot_steal_another_orders_stock(self):
        product = ProductFactory(stock=10)
        user = CustomUserFactory()
        order_a = OrderFactory(user=user, stock_reserved=True)
        order_b = OrderFactory(user=user, stock_reserved=True)
        OrderItemFactory(order=order_a, product=product, quantity=5)
        OrderItemFactory(order=order_b, product=product, quantity=5)
        product.reserve_stock(5)
        product.reserve_stock(5)

        order_a.release_reserved_stock()
        order_a.release_reserved_stock()

        product.refresh_from_db()
        order_a.refresh_from_db()
        order_b.refresh_from_db()
        assert product.reserved_stock == 5
        assert order_a.stock_reserved is False
        assert order_b.stock_reserved is True

    def test_release_keeps_flag_when_a_line_cannot_be_released(self):
        product_a = ProductFactory(stock=10)
        product_b = ProductFactory(stock=10)
        order = OrderFactory(stock_reserved=True)
        OrderItemFactory(order=order, product=product_a, quantity=2)
        OrderItemFactory(order=order, product=product_b, quantity=2)
        product_a.reserve_stock(2)
        product_b.reserve_stock(2)
        # product_b lost one unit of its reservation elsewhere.
        Product.objects.filter(pk=product_b.pk).update(reserved_stock=1)

        released = order.release_reserved_stock()

        order.refresh_from_db()
        product_a.refresh_from_db()
        product_b.refresh_from_db()
        assert released == 1
        assert product_a.reserved_stock == 0
        # The failed line is neither swallowed nor followed by clearing the
        # flag: the order keeps it for reconciliation.
        assert product_b.reserved_stock == 1
        assert order.stock_reserved is True

    def test_consume_reservation_is_idempotent(self):
        product = ProductFactory(stock=10)
        order = OrderFactory(stock_reserved=True)
        OrderItemFactory(order=order, product=product, quantity=2)
        product.reserve_stock(2)

        order.consume_reserved_stock()
        order.consume_reserved_stock()

        product.refresh_from_db()
        order.refresh_from_db()
        assert product.stock == 8
        assert product.reserved_stock == 0
        assert order.stock_reserved is False


class TestShippingAddress:
    def test_default_shipping_address(self):
        addr = ShippingAddressFactory(is_default=True)
        assert addr.is_default is True


class TestOrderItem:
    def test_order_item_creation(self):
        item = OrderItemFactory(quantity=2)
        assert item.quantity == 2
        assert item.price > 0


class TestRefund:
    def test_default_status(self):
        order = OrderFactory()
        refund = Refund.objects.create(order=order, reason="Damaged")
        assert refund.status == 'pending'

    def test_database_allows_only_one_open_refund_per_order(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First')

        with pytest.raises(IntegrityError):
            with db_transaction.atomic():
                Refund.objects.create(order=order, reason='Second')

    def test_rejected_refund_does_not_block_a_new_open_one(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First', status='rejected')

        refund = Refund.objects.create(order=order, reason='Second')

        assert refund.status == 'pending'

    def test_get_or_create_resolves_a_lost_insert_race(self, monkeypatch):
        order = OrderFactory()
        winner = Refund.objects.create(order=order, reason='First')
        real_open = Order.open_refund_request
        reads = []

        def stale_then_real(self):
            # The losing request checked before the winner committed.
            if not reads:
                reads.append(self.pk)
                return None
            return real_open(self)

        monkeypatch.setattr(Order, 'open_refund_request', stale_then_real)

        refund, created = order.get_or_create_refund_request('Second')

        assert refund.pk == winner.pk
        assert created is False
        assert Refund.objects.filter(order=order).count() == 1
