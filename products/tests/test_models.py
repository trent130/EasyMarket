from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from products.models import Product
from products.serializers import ProductDetailSerializer, ProductListSerializer, ProductVariantSerializer
from tests.factories import (
    CategoryFactory,
    ProductFactory,
    ProductVariantFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestCategory:
    def test_slug_auto_generated(self):
        cat = CategoryFactory(name="My Category")
        assert cat.slug == "my-category"

    def test_str(self):
        cat = CategoryFactory(name="Books")
        assert str(cat) == "Books"

    def test_active_products_count(self):
        cat = CategoryFactory()
        ProductFactory(category=cat, is_active=True)
        ProductFactory(category=cat, is_active=True)
        ProductFactory(category=cat, is_active=False)
        assert cat.active_products_count == 2


class TestProductValidation:
    def test_negative_price_rejected(self):
        student = StudentFactory()
        category = CategoryFactory()
        p = ProductFactory.build(price=Decimal("-10.00"), student=student, category=category)
        with pytest.raises(ValidationError) as exc:
            p.full_clean()
        assert 'price' in exc.value.error_dict

    def test_min_price_allowed(self):
        student = StudentFactory()
        category = CategoryFactory()
        p = ProductFactory.build(price=Decimal("0.01"), student=student, category=category)
        p.full_clean()

    def test_negative_stock_rejected(self):
        student = StudentFactory()
        category = CategoryFactory()
        p = ProductFactory.build(stock=-1, student=student, category=category)
        with pytest.raises(ValidationError) as exc:
            p.full_clean()
        assert 'stock' in exc.value.error_dict

    def test_reserved_exceeds_stock_rejected(self):
        student = StudentFactory()
        category = CategoryFactory()
        p = ProductFactory.build(stock=5, reserved_stock=10, student=student, category=category)
        with pytest.raises(ValidationError) as exc:
            p.full_clean()
        assert 'reserved_stock' in exc.value.error_dict


class TestProductSlug:
    def test_slug_generated_on_save(self):
        p = ProductFactory(title="Calculus 101")
        assert p.slug.startswith("calculus-101")

    def test_unique_slugs(self):
        p1 = ProductFactory(title="Same Title")
        p2 = ProductFactory(title="Same Title")
        assert p1.slug != p2.slug


class TestProductStock:
    def test_available_stock(self):
        p = ProductFactory(stock=10, reserved_stock=3)
        assert p.available_stock == 7

    def test_available_stock_no_reservation(self):
        p = ProductFactory(stock=10, reserved_stock=0)
        assert p.available_stock == 10

    def test_available_stock_floor_at_zero(self):
        p = ProductFactory(stock=5)
        Product.objects.filter(pk=p.pk).update(stock=2, reserved_stock=5)
        p.refresh_from_db()
        assert p.available_stock == 0

    def test_is_in_stock_true(self):
        p = ProductFactory(stock=10, reserved_stock=3)
        assert p.is_in_stock() is True

    def test_is_in_stock_false_when_exhausted(self):
        p = ProductFactory(stock=5, reserved_stock=5)
        assert p.is_in_stock() is False

    def test_reserve_stock_reduces_available(self):
        p = ProductFactory(stock=10)
        p.reserve_stock(3)
        p.refresh_from_db()
        assert p.reserved_stock == 3

    def test_reserve_stock_insufficient_raises(self):
        p = ProductFactory(stock=2)
        with pytest.raises(ValidationError, match="Not enough stock"):
            p.reserve_stock(5)

    def test_release_stock(self):
        p = ProductFactory(stock=10, reserved_stock=5)
        p.release_stock(3)
        p.refresh_from_db()
        assert p.reserved_stock == 2

    def test_default_category(self):
        student = StudentFactory()
        product = Product.objects.create(
            title="Default Cat Test",
            description="Desc",
            price=Decimal("10.00"),
            student=student,
            condition="new",
            stock=5,
        )
        assert product.category is not None
        assert product.category.name == "Uncategorized"

    def test_update_stock_changes_total(self):
        p = ProductFactory(stock=5)
        p.update_stock(20)
        p.refresh_from_db()
        assert p.stock == 20

    def test_update_stock_negative_reserved_rejected(self):
        p = ProductFactory(stock=5, reserved_stock=5)
        with pytest.raises(ValidationError, match="reserved stock"):
            p.update_stock(2)

    def test_save_does_not_write_back_stale_reserved_stock(self):
        product = ProductFactory(stock=5)
        stale = Product.objects.get(pk=product.pk)  # loaded: reserved 0
        product.reserve_stock(2)  # a buyer reserves afterwards

        stale.title = "Renamed after the reservation"
        stale.save()

        stale.refresh_from_db()
        assert stale.title == "Renamed after the reservation"
        assert stale.reserved_stock == 2

    def test_update_stock_rechecks_reserved_in_database(self):
        product = ProductFactory(stock=5)
        stale = Product.objects.get(pk=product.pk)  # loaded: reserved 0
        product.reserve_stock(4)

        with pytest.raises(ValidationError, match="reserved stock"):
            stale.update_stock(2)

        stale.refresh_from_db()
        assert stale.stock == 5

    def test_stale_seller_patch_keeps_buyer_reservation(self):
        from types import SimpleNamespace

        from products.serializers import ProductUpdateSerializer

        product = ProductFactory(stock=5)
        seller = product.student.user
        stale = Product.objects.get(pk=product.pk)  # seller's view: reserved 0
        product.reserve_stock(2)  # buyer reserves in the meantime

        serializer = ProductUpdateSerializer(
            stale,
            data={"stock": 4},
            partial=True,
            context={"request": SimpleNamespace(user=seller)},
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()

        product.refresh_from_db()
        assert product.stock == 4
        assert product.reserved_stock == 2

    def test_stale_seller_patch_cannot_drop_below_reserved(self):
        from types import SimpleNamespace

        from rest_framework.exceptions import ValidationError as DRFValidationError

        from products.serializers import ProductUpdateSerializer

        product = ProductFactory(stock=5)
        seller = product.student.user
        stale = Product.objects.get(pk=product.pk)
        product.reserve_stock(2)

        serializer = ProductUpdateSerializer(
            stale,
            data={"stock": 1},
            partial=True,
            context={"request": SimpleNamespace(user=seller)},
        )
        assert serializer.is_valid(), serializer.errors
        with pytest.raises(DRFValidationError):
            serializer.save()

        product.refresh_from_db()
        assert product.stock == 5
        assert product.reserved_stock == 2


class TestProductVariant:
    def test_price_with_product(self):
        variant = ProductVariantFactory(price_adjustment="5.00")
        product = ProductFactory()
        product.variants.add(variant)
        serializer = ProductVariantSerializer(variant)
        data = serializer.data
        assert "final_price" in data

    def test_str(self):
        v = ProductVariantFactory(name="Large", sku="LARGE001")
        assert str(v) == "Large - LARGE001"

    def test_reserved_stock_is_read_only(self):
        variant = ProductVariantFactory(reserved_stock=3)
        serializer = ProductVariantSerializer(
            variant, data={"reserved_stock": 0}, partial=True
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        variant.refresh_from_db()
        assert variant.reserved_stock == 3

    def test_unique_sku(self):
        ProductVariantFactory(sku="DUPESKU")
        with pytest.raises(Exception):
            ProductVariantFactory(sku="DUPESKU")


class TestProductProperties:
    def test_increment_views(self):
        p = ProductFactory(views_count=0)
        p.increment_views()
        p.refresh_from_db()
        assert p.views_count == 1

    def test_average_rating_no_reviews(self):
        p = ProductFactory()
        assert p.average_rating == 0

    def test_review_count_no_reviews(self):
        p = ProductFactory()
        assert p.review_count == 0


class TestProductStatusFields:
    """Read-only is_active / is_draft / status fields used by the my-products page."""

    def test_list_status_active(self):
        product = ProductFactory(is_active=True, is_draft=False, stock=5)
        data = ProductListSerializer(product).data
        assert data['is_active'] is True
        assert data['is_draft'] is False
        assert data['status'] == 'active'

    def test_list_status_sold_when_out_of_stock(self):
        product = ProductFactory(stock=0)
        assert ProductListSerializer(product).data['status'] == 'sold'

    def test_list_status_draft(self):
        product = ProductFactory(is_draft=True)
        assert ProductListSerializer(product).data['status'] == 'draft'

    def test_list_status_inactive(self):
        product = ProductFactory(is_active=False)
        assert ProductListSerializer(product).data['status'] == 'inactive'

    def test_status_precedence_sold_over_draft(self):
        product = ProductFactory(stock=0, is_draft=True)
        assert ProductListSerializer(product).data['status'] == 'sold'

    def test_status_precedence_draft_over_inactive(self):
        product = ProductFactory(is_draft=True, is_active=False)
        assert ProductListSerializer(product).data['status'] == 'draft'

    def test_detail_exposes_status_fields(self):
        product = ProductFactory(is_active=False, is_draft=False, stock=3)
        data = ProductDetailSerializer(product).data
        assert data['is_active'] is False
        assert data['is_draft'] is False
        assert data['status'] == 'inactive'

    def test_detail_status_draft(self):
        product = ProductFactory(is_draft=True)
        assert ProductDetailSerializer(product).data['status'] == 'draft'

    def test_list_status_fields_are_read_only(self):
        product = ProductFactory(is_active=True, is_draft=False, stock=5)
        serializer = ProductListSerializer(
            product,
            data={'is_active': False, 'is_draft': True, 'status': 'sold'},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        product.refresh_from_db()
        assert product.is_active is True
        assert product.is_draft is False
        assert product.stock == 5

    def test_detail_status_fields_are_read_only(self):
        product = ProductFactory(is_active=True, is_draft=False, stock=5)
        serializer = ProductDetailSerializer(
            product,
            data={'is_active': False, 'is_draft': True, 'status': 'sold'},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        serializer.save()
        product.refresh_from_db()
        assert product.is_active is True
        assert product.is_draft is False
        assert product.stock == 5

    def test_my_products_api_exposes_status(self, client, jwt_client_factory):
        student = StudentFactory()
        ProductFactory(student=student, title="Available", is_active=True, is_draft=False, stock=3)
        ProductFactory(student=student, title="Sold Out", is_active=True, is_draft=False, stock=0)
        ProductFactory(student=student, title="Unpublished", is_active=True, is_draft=True, stock=3)
        ProductFactory(student=student, title="Hidden", is_active=False, is_draft=False, stock=3)
        client = jwt_client_factory(student.user)

        resp = client.get("/api/products/products/my-products/")

        assert resp.status_code == 200
        by_title = {item['title']: item for item in resp.json()['results']}
        assert by_title['Available']['status'] == 'active'
        assert by_title['Sold Out']['status'] == 'sold'
        assert by_title['Unpublished']['status'] == 'draft'
        assert by_title['Hidden']['status'] == 'inactive'
        assert by_title['Hidden']['is_active'] is False
        assert by_title['Unpublished']['is_draft'] is True


class TestSellerUserIdField:
    """seller_user_id exposes the seller's CustomUser id, not the Student id."""

    def test_list_exposes_seller_user_id(self):
        product = ProductFactory()
        assert ProductListSerializer(product).data['seller_user_id'] == str(product.student.user_id)

    def test_detail_exposes_seller_user_id(self):
        product = ProductFactory()
        assert ProductDetailSerializer(product).data['seller_user_id'] == str(product.student.user_id)
