from decimal import Decimal

import pytest
from django.core.cache import cache
from django.utils import timezone

from orders.models import Order, OrderItem
from products.models import Product
from products.serializers import ProductDetailSerializer
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
    ReviewFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestProductStatsAnnotations:
    """Rating, wishlist and paid-sale stats come from queryset annotations.

    The query-count assertions pin the counts so a regression back to a
    per-product aggregate (N+1) fails here instead of only in production.
    """

    LIST_URL = '/api/products/products/'

    def _row(self, response, product):
        return next(row for row in response.json()['results'] if row['id'] == product.id)

    def test_product_list_query_count_is_constant(self, client, django_assert_num_queries):
        ProductFactory()
        # Pagination count + products + prefetched reviews + prefetched variants.
        with django_assert_num_queries(4):
            assert client.get(self.LIST_URL).status_code == 200

        for _ in range(5):
            ProductFactory()
        with django_assert_num_queries(4):
            assert client.get(self.LIST_URL).status_code == 200

    def test_product_list_wishlist_query_count_is_constant(self, jwt_client_factory, django_assert_num_queries):
        student = StudentFactory()
        client = jwt_client_factory(student.user)
        ProductFactory()
        # One extra query for the JWT user; the wishlist flag is an Exists
        # annotation, so it adds no query per product.
        with django_assert_num_queries(5):
            assert client.get(self.LIST_URL).status_code == 200

        for _ in range(5):
            ProductFactory()
        with django_assert_num_queries(5):
            assert client.get(self.LIST_URL).status_code == 200

    def test_product_detail_query_count(self, client, django_assert_num_queries):
        product = ProductFactory()
        cache.clear()
        with django_assert_num_queries(10):
            assert client.get(f'/api/products/products/{product.slug}/').status_code == 200

    def test_list_rating_uses_annotation(self, client):
        product = ProductFactory()
        ReviewFactory(product=product, reviewer=CustomUserFactory(), rating=3)
        ReviewFactory(product=product, reviewer=CustomUserFactory(), rating=5)

        row = self._row(client.get(self.LIST_URL), product)

        assert row['average_rating'] == 4.0

    def test_list_wishlist_flag_uses_annotation(self, jwt_client_factory):
        student = StudentFactory()
        wishlisted = ProductFactory()
        other = ProductFactory()
        student.user.wishlist.products.add(wishlisted)
        client = jwt_client_factory(student.user)

        response = client.get(self.LIST_URL)

        assert self._row(response, wishlisted)['is_wishlisted'] is True
        assert self._row(response, other)['is_wishlisted'] is False

    def test_detail_reports_paid_sales_stats(self, client):
        product = ProductFactory(price=Decimal('25.00'))
        buyer = CustomUserFactory()
        paid = Order.objects.create(
            user=buyer,
            total_amount=Decimal('50.00'),
            payment_status=True,
            payment_date=timezone.now(),
            payment_method='CASH',
        )
        OrderItem.objects.create(order=paid, product=product, quantity=2, price=Decimal('25.00'))
        unpaid = Order.objects.create(
            user=buyer,
            total_amount=Decimal('25.00'),
            payment_method='CASH',
        )
        OrderItem.objects.create(order=unpaid, product=product, quantity=1, price=Decimal('25.00'))
        cache.clear()

        body = client.get(f'/api/products/products/{product.slug}/').json()

        assert body['total_sales'] == 2
        assert body['total_revenue'] == 50.0
        assert body['last_sale_date'] is not None
        assert body['statistics']['total_sales'] == 2
        assert body['statistics']['total_revenue'] == 50.0
        assert self._row(client.get(self.LIST_URL), product)['total_sales'] == 2


    def test_stats_do_not_multiply_across_joins(self, client):
        product = ProductFactory()
        ReviewFactory(product=product, reviewer=CustomUserFactory(), rating=2)
        ReviewFactory(product=product, reviewer=CustomUserFactory(), rating=4)
        buyer = CustomUserFactory()
        paid = Order.objects.create(
            user=buyer,
            total_amount=Decimal('30.00'),
            payment_status=True,
            payment_date=timezone.now(),
            payment_method='CASH',
        )
        OrderItem.objects.create(order=paid, product=product, quantity=1, price=Decimal('10.00'))
        OrderItem.objects.create(order=paid, product=product, quantity=3, price=Decimal('5.00'))
        cache.clear()

        row = self._row(client.get(self.LIST_URL), product)

        # Two reviews and two order items must not multiply each other.
        assert row['average_rating'] == 3.0
        assert row['total_sales'] == 4
        detail = client.get(f'/api/products/products/{product.slug}/').json()
        assert detail['total_sales'] == 4
        assert detail['total_revenue'] == 25.0
        assert detail['statistics']['review_count'] == 2


    def test_last_sale_date_is_identical_annotated_and_fallback(self, client):
        product = ProductFactory()
        order = Order.objects.create(
            user=CustomUserFactory(),
            total_amount=Decimal('10.00'),
            payment_status=True,
            payment_method='CASH',
        )
        OrderItem.objects.create(order=order, product=product, quantity=1, price=Decimal('10.00'))
        cache.clear()

        annotated = client.get(f'/api/products/products/{product.slug}/').json()
        fallback = ProductDetailSerializer(Product.objects.get(pk=product.pk)).data

        # No payment date: both paths fall back to the order creation date.
        from django.utils.dateparse import parse_datetime

        assert annotated['last_sale_date'] is not None
        assert parse_datetime(annotated['last_sale_date']) == fallback['last_sale_date']


class TestProductViewCounter:
    """The detail response shows the live counter, cached or not."""

    def test_detail_increments_and_returns_live_count(self, client):
        product = ProductFactory(views_count=0)
        cache.clear()

        body = client.get(f'/api/products/products/{product.slug}/').json()

        assert body['views_count'] == 1
        assert body['statistics']['views_count'] == 1
        product.refresh_from_db()
        assert product.views_count == 1

    def test_cached_detail_does_not_serve_a_stale_count(self, client):
        product = ProductFactory(views_count=0)
        cache.clear()
        assert client.get(f'/api/products/products/{product.slug}/').json()['views_count'] == 1

        # The increment is rate limited, so this request is served from the
        # cached payload; the counter must still be read fresh.
        Product.objects.filter(pk=product.pk).update(views_count=42)

        body = client.get(f'/api/products/products/{product.slug}/').json()

        assert body['views_count'] == 42
        assert body['statistics']['views_count'] == 42

    def test_retrieve_by_slug_returns_live_count(self, client):
        product = ProductFactory(views_count=0)
        cache.clear()

        body = client.get(f'/api/products/products/slug/{product.slug}/').json()

        assert body['views_count'] == 1
