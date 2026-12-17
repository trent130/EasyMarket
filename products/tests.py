from decimal import Decimal

import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

from orders.models import Order, OrderItem
from products.models import Product
from products.serializers import ProductDetailSerializer, ProductListSerializer, ProductVariantSerializer
from tests.factories import (
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
    ProductVariantFactory,
    ReviewFactory,
    StudentFactory,
)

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


class TestProductAPI:
    def test_category_list(self, client):
        CategoryFactory(name="Books")
        CategoryFactory(name="Electronics")
        resp = client.get("/api/products/categories/")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) >= 2

    def test_product_list(self, client):
        ProductFactory(title="Product A")
        ProductFactory(title="Product B")
        resp = client.get("/api/products/products/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] >= 2

    def test_product_list_excludes_inactive_and_drafts(self, client):
        ProductFactory(title="Visible", is_active=True, is_draft=False)
        ProductFactory(title="Inactive", is_active=False, is_draft=False)
        ProductFactory(title="Draft", is_active=True, is_draft=True)

        resp = client.get("/api/products/products/")

        assert resp.status_code == 200
        titles = {product["title"] for product in resp.json()["results"]}
        assert titles == {"Visible"}

    def test_product_detail_by_slug(self, client):
        p = ProductFactory(title="Unique Detail")
        resp = client.get(f"/api/products/products/slug/{p.slug}/")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Unique Detail"

    def test_featured_products(self, client):
        ProductFactory(featured=True)
        ProductFactory(featured=True)
        resp = client.get("/api/products/products/featured/")
        assert resp.status_code == 200
        assert len(resp.json()) >= 2

    def test_trending_products(self, client):
        ProductFactory()
        resp = client.get("/api/products/products/trending/")
        assert resp.status_code == 200

    def test_conditions_endpoint(self, client):
        resp = client.get("/api/products/products/conditions/")
        assert resp.status_code == 200

    def test_search_endpoint(self, client):
        ProductFactory(title="Searchable Item")
        resp = client.get("/api/products/products/search/", {"q": "Searchable"})
        assert resp.status_code == 200

    def test_my_products_requires_auth(self, client):
        resp = client.get("/api/products/products/my-products/")
        assert resp.status_code == 401

    def test_product_detail_by_id(self, client):
        p = ProductFactory(title="Detail by ID")
        resp = client.get(f"/api/products/products/{p.id}/")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Detail by ID"

    def test_product_detail_by_slug_lookup(self, client):
        p = ProductFactory(title="Detail by Slug")
        resp = client.get(f"/api/products/products/{p.slug}/")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Detail by Slug"

    def test_create_product_requires_auth(self, client):
        resp = client.post("/api/products/products/", {"title": "Test"})
        assert resp.status_code == 401

    def test_create_product_authenticated(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)
        category = CategoryFactory()
        resp = client.post(
            "/api/products/products/",
            {
                "title": "New Product", "description": "Desc",
                "price": "19.99", "category": category.id,
                "condition": "new", "stock": 10
            },
        )
        assert resp.status_code == 201

    def test_create_product_admin_without_student_returns_403(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')
        client = jwt_client_factory(admin)
        category = CategoryFactory()

        resp = client.post(
            "/api/products/products/",
            {
                "title": "Admin Product", "description": "Desc",
                "price": "19.99", "category": category.id,
                "condition": "new", "stock": 10
            },
        )

        assert resp.status_code == 403
        assert "Admin accounts cannot use seller endpoints" in resp.json()["detail"]
        assert not Product.objects.filter(title="Admin Product").exists()

    def test_my_products_admin_without_student_returns_403(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')
        client = jwt_client_factory(admin)

        resp = client.get("/api/products/products/my-products/")

        assert resp.status_code == 403

    def test_save_draft_admin_without_student_returns_403(self, client, jwt_client_factory):
        admin = CustomUserFactory(is_staff=True, is_superuser=True, user_type='admin')
        client = jwt_client_factory(admin)

        resp = client.post(
            "/api/products/products/draft/",
            {"title": "Admin Draft", "description": "Desc", "price": "10.00"},
        )

        assert resp.status_code == 403
        assert not Product.objects.filter(title="Admin Draft").exists()

    def test_my_products_authenticated(self, client, jwt_client_factory):
        student = StudentFactory()
        ProductFactory(student=student)
        ProductFactory(student=student)
        client = jwt_client_factory(student.user)
        resp = client.get(
            "/api/products/products/my-products/",
        )
        assert resp.status_code == 200
        assert resp.json()["count"] >= 2

    def test_create_product_invalid_price(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)
        category = CategoryFactory()
        resp = client.post(
            "/api/products/products/",
            {
                "title": "Bad", "description": "Desc",
                "price": "-5.00", "category": category.id,
                "condition": "new", "stock": 10
            },
        )
        assert resp.status_code == 400

    def test_update_product(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, title="Original")
        client = jwt_client_factory(student.user)
        resp = client.patch(
            f"/api/products/products/{product.slug}/",
            {"title": "Updated Title", "price": "29.99"},
            content_type="application/json",
        )
        assert resp.status_code == 200

    def test_update_product_rejects_a_different_owner(self, client, jwt_client_factory):
        owner = StudentFactory()
        other_student = StudentFactory()
        product = ProductFactory(student=owner, title="Original")
        client = jwt_client_factory(other_student.user)

        resp = client.patch(
            f"/api/products/products/{product.slug}/",
            {"title": "Should not change", "price": "29.99"},
            content_type="application/json",
        )

        assert resp.status_code == 404
        product.refresh_from_db()
        assert product.title == "Original"

    def test_delete_product_image_requires_ownership(self, client, jwt_client_factory):
        from django.core.files.storage import default_storage
        from django.core.files.uploadedfile import SimpleUploadedFile

        owner = StudentFactory()
        other_student = StudentFactory()
        product = ProductFactory(student=owner)
        product.image = SimpleUploadedFile(
            "owned-image.jpg",
            b"not-a-real-image",
            content_type="image/jpeg",
        )
        product.save()
        image_path = product.image.name

        client = jwt_client_factory(other_student.user)
        response = client.delete(
            "/api/products/products/my-products/delete-image/",
            {"image_url": f"/media/{image_path}"},
            content_type="application/json",
        )

        assert response.status_code == 404
        assert default_storage.exists(image_path)
        product.image.delete(save=False)

    def test_delete_product(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student)
        client = jwt_client_factory(student.user)
        resp = client.delete(
            f"/api/products/products/{product.slug}/",
        )
        assert resp.status_code == 204

    def test_update_product_requires_auth(self, client):
        product = ProductFactory()
        resp = client.patch(f"/api/products/products/{product.slug}/", {"title": "Hack"})
        assert resp.status_code == 401

    def test_delete_product_requires_auth(self, client):
        product = ProductFactory()
        resp = client.delete(f"/api/products/products/{product.slug}/")
        assert resp.status_code == 401

    def test_bulk_action_requires_auth(self, client):
        resp = client.post("/api/products/products/bulk_action/", {})
        assert resp.status_code == 401

    def test_update_stock_requires_auth(self, client):
        resp = client.post("/api/products/products/1/update_stock/", {})
        assert resp.status_code == 401

    def test_validate_product(self, client, jwt_client_factory):
        student = StudentFactory()
        cat = CategoryFactory()
        client = jwt_client_factory(student.user)
        resp = client.post(
            "/api/products/products/validate_product/",
            {"title": "Valid", "description": "Desc", "price": "10.00", "category": cat.id, "condition": "new", "stock": 5},
            content_type="application/json",
        )
        assert resp.status_code == 200

    def test_update_stock_authenticated(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, stock=10)
        client = jwt_client_factory(student.user)
        resp = client.post(
            f"/api/products/products/{product.slug}/update_stock/",
            {"stock": 5},
            content_type="application/json",
        )
        assert resp.status_code == 200

    def test_bulk_action_authenticated(self, client, jwt_client_factory):
        student = StudentFactory()
        p1 = ProductFactory(student=student)
        p2 = ProductFactory(student=student)
        client = jwt_client_factory(student.user)
        resp = client.post(
            "/api/products/products/bulk-action/",
            {"product_ids": [p1.id, p2.id], "action": "deactivate"},
            content_type="application/json",
        )
        assert resp.status_code == 204

    def test_save_draft(self, client, jwt_client_factory):
        student = StudentFactory()
        cat = CategoryFactory()
        client = jwt_client_factory(student.user)
        resp = client.post(
            "/api/products/products/my-products/draft/",
            {"title": "Draft Product", "description": "Draft desc", "category": cat.id, "price": "15.00", "condition": "new"},
            content_type="application/json",
        )
        assert resp.status_code == 201

    def test_save_draft_persists_textbook_fields(self, client, jwt_client_factory):
        student = StudentFactory()
        cat = CategoryFactory()
        client = jwt_client_factory(student.user)

        resp = client.post(
            "/api/products/products/my-products/draft/",
            {
                "title": "Linear Algebra",
                "description": "Textbook",
                "category": cat.id,
                "price": "15.00",
                "condition": "new",
                "isbn": "9780000000456",
                "author": "Strang",
                "edition": "5th",
                "course_code": "MATH101",
                "subject": "Mathematics",
                "exchange_option": "sell",
            },
            content_type="application/json",
        )

        assert resp.status_code == 201
        body = resp.json()
        assert body['isbn'] == "9780000000456"
        assert body['author'] == "Strang"
        assert body['edition'] == "5th"
        assert body['course_code'] == "MATH101"
        assert body['subject'] == "Mathematics"
        assert body['exchange_option'] == "sell"

        from products.models import Product
        draft = Product.objects.get(pk=body['id'])
        assert draft.isbn == "9780000000456"
        assert draft.course_code == "MATH101"

    def test_manage_draft_get(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, is_active=False, is_draft=True)
        client = jwt_client_factory(student.user)
        resp = client.get(
            f"/api/products/products/my-products/draft/{product.id}/",
        )
        assert resp.status_code == 200

    def test_publish_draft(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, is_active=False, is_draft=True)
        client = jwt_client_factory(student.user)
        resp = client.post(
            f"/api/products/products/my-products/draft/{product.id}/publish/",
        )
        assert resp.status_code == 200

    def test_manage_draft_patch(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, is_active=False, is_draft=True)
        client = jwt_client_factory(student.user)
        resp = client.patch(
            f"/api/products/products/my-products/draft/{product.id}/",
            {"title": "Updated Draft", "price": "25.00"},
            content_type="application/json",
        )
        assert resp.status_code == 200

    def test_manage_draft_delete(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, is_active=False, is_draft=True)
        client = jwt_client_factory(student.user)
        resp = client.delete(
            f"/api/products/products/my-products/draft/{product.id}/",
        )
        assert resp.status_code == 204

    def test_retrieve_by_slug(self, client):
        product = ProductFactory()
        resp = client.get(f"/api/products/products/slug/{product.slug}/")
        assert resp.status_code == 200

    def test_search_public(self, client):
        ProductFactory(title="Searchable Book")
        resp = client.get("/api/products/products/search/", {"q": "Searchable"})
        assert resp.status_code == 200

    def test_search_q_narrows_results(self, client):
        matching = ProductFactory(title="Linear Algebra Notes", is_active=True)
        ProductFactory(title="Physics Handbook", is_active=True)

        resp = client.get("/api/products/products/search/", {"q": "Linear Algebra"})

        assert resp.status_code == 200
        assert {row["id"] for row in resp.json()["results"]} == {matching.id}

    def test_trending(self, client):
        ProductFactory()
        resp = client.get("/api/products/products/trending/")
        assert resp.status_code == 200

    def test_conditions(self, client):
        resp = client.get("/api/products/products/conditions/")
        assert resp.status_code == 200

    def test_featured(self, client):
        ProductFactory(is_active=True)
        resp = client.get("/api/products/products/featured/")
        assert resp.status_code == 200

    def test_my_products_list_authenticated(self, client, jwt_client_factory):
        student = StudentFactory()
        ProductFactory(student=student)
        client = jwt_client_factory(student.user)
        resp = client.get(
            "/api/products/products/my-products/",
        )
        assert resp.status_code == 200

    def test_category_products(self, client):
        cat = CategoryFactory()
        ProductFactory(category=cat, is_active=True)
        resp = client.get(f"/api/products/categories/{cat.slug}/products/")
        assert resp.status_code == 200
        cat = CategoryFactory()
        ProductFactory(category=cat, is_active=True)
        resp = client.get(f"/api/products/categories/{cat.slug}/products/")
        assert resp.status_code == 200

    def test_category_detail_by_slug(self, client):
        from django.core.cache import cache

        category = CategoryFactory()
        cache.clear()

        response = client.get(f"/api/products/categories/{category.slug}/")

        assert response.status_code == 200
        assert response.json()["slug"] == category.slug

    def test_category_list_excludes_inactive_categories(self, client):
        from django.core.cache import cache

        CategoryFactory(name="Visible category", is_active=True)
        CategoryFactory(name="Hidden category", is_active=False)
        cache.clear()

        response = client.get("/api/products/categories/")

        assert response.status_code == 200
        names = {item["name"] for item in response.json()["results"]}
        assert "Visible category" in names
        assert "Hidden category" not in names

    def test_category_stats(self, client):
        category = CategoryFactory()
        ProductFactory(category=category, is_active=True)

        response = client.get("/api/products/categories/stats/")

        assert response.status_code == 200
        result = next(item for item in response.json()["categories"] if item["id"] == category.id)
        assert result["product_count"] == 1

    def test_upload_image_no_image(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)
        resp = client.post(
            "/api/products/products/my-products/upload-image/",
            {},
        )
        assert resp.status_code == 400

    def test_upload_image_requires_auth(self, client):
        resp = client.post(
            "/api/products/products/my-products/upload-image/",
            {},
        )
        assert resp.status_code == 401

    def test_delete_image_missing_url(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)
        resp = client.delete(
            "/api/products/products/my-products/delete-image/",
            {},
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_product_detail_not_found(self, client):
        resp = client.get("/api/products/products/nonexistent-slug/")
        assert resp.status_code == 404

    def test_retrieve_by_slug_not_found(self, client):
        resp = client.get("/api/products/products/slug/nonexistent-slug/")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Product not found"

    def test_product_update_wrong_user(self, client, jwt_client_factory):
        student = StudentFactory()
        other = StudentFactory()
        product = ProductFactory(student=student)
        client = jwt_client_factory(other.user)
        resp = client.patch(
            f"/api/products/products/{product.slug}/",
            {"title": "Hacked"},
            content_type="application/json",
        )
        # The owner-only queryset hides the product, so DRF answers 404 rather
        # than 400 (there is nothing to validate against for a non-owner).
        assert resp.status_code == 404
        product.refresh_from_db()
        assert product.title != "Hacked"

    def test_product_with_variants_detail(self, client):
        variant = ProductVariantFactory()
        product = ProductFactory()
        product.variants.add(variant)
        resp = client.get(f"/api/products/products/{product.slug}/")
        assert resp.status_code == 200

    def test_increment_views_model(self):
        product = ProductFactory()
        product.increment_views()
        product.refresh_from_db()
        assert product.views_count == 1

    def test_increment_views_multiple(self):
        product = ProductFactory()
        product.increment_views()
        product.increment_views()
        product.refresh_from_db()
        assert product.views_count == 2


class TestMyProductsFilters:
    """Query params the seller dashboard sends to my-products."""

    URL = '/api/products/products/my-products/'

    def _seller(self, jwt_client_factory):
        student = StudentFactory()
        return student, jwt_client_factory(student.user)

    def _ids(self, response):
        return {row['id'] for row in response.json()['results']}

    def test_status_filters_are_disjoint(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        active = ProductFactory(student=student, is_active=True, is_draft=False, stock=5)
        draft = ProductFactory(student=student, is_draft=True)
        sold = ProductFactory(student=student, is_draft=False, stock=0)

        active_ids = self._ids(client.get(self.URL, {'status': 'active'}))
        draft_ids = self._ids(client.get(self.URL, {'status': 'draft'}))
        sold_ids = self._ids(client.get(self.URL, {'status': 'sold'}))
        all_ids = self._ids(client.get(self.URL, {'status': 'all'}))

        assert active_ids == {active.id}
        assert draft_ids == {draft.id}
        assert sold_ids == {sold.id}
        assert all_ids == {active.id, draft.id, sold.id}

    def test_status_only_returns_own_products(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)
        ProductFactory()

        resp = client.get(self.URL, {'status': 'active'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

    def test_invalid_status_is_ignored(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)

        resp = client.get(self.URL, {'status': 'bogus'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1

    def test_is_draft_still_works(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        draft = ProductFactory(student=student, is_draft=True)
        ProductFactory(student=student, is_draft=False)

        resp = client.get(self.URL, {'is_draft': 'true'})

        assert resp.status_code == 200
        assert self._ids(resp) == {draft.id}

    def test_search_narrows_by_title(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        matching = ProductFactory(student=student, title='Linear Algebra Notes')
        ProductFactory(student=student, title='Physics Handbook')

        resp = client.get(self.URL, {'search': 'Linear Algebra'})

        assert resp.status_code == 200
        assert self._ids(resp) == {matching.id}

    def test_category_filters_by_slug_and_id(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        category = CategoryFactory()
        matching = ProductFactory(student=student, category=category)
        ProductFactory(student=student)

        by_slug = client.get(self.URL, {'category': category.slug})
        by_id = client.get(self.URL, {'category': str(category.id)})

        assert self._ids(by_slug) == {matching.id}
        assert self._ids(by_id) == {matching.id}

    def test_page_size_and_limit_control_page_length(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        for _ in range(3):
            ProductFactory(student=student)

        by_page_size = client.get(self.URL, {'page_size': 2})
        by_limit = client.get(self.URL, {'limit': 1})

        assert len(by_page_size.json()['results']) == 2
        assert len(by_limit.json()['results']) == 1

    def test_invalid_page_size_falls_back_to_default(self, jwt_client_factory):
        student, client = self._seller(jwt_client_factory)
        ProductFactory(student=student)

        resp = client.get(self.URL, {'page_size': 'nope', 'limit': '-4'})

        assert resp.status_code == 200
        assert resp.json()['count'] == 1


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


def _png_upload(name='product.png'):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (2, 2), 'red').save(buffer, format='PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


def _oversized_png_upload(name='huge.png', size=(10000, 10000)):
    """A tiny-on-disk PNG that decodes to 100 megapixels (the audit's case)."""
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('1', size).save(buffer, format='PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


class TestProductImageRoundtrip:
    def test_upload_rejects_oversized_pixel_count(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)

        resp = client.post(
            '/api/products/products/my-products/upload-image/',
            {'image': _oversized_png_upload()},
        )

        assert resp.status_code == 400
        assert 'image' in resp.json()

    def test_upload_then_delete_removes_the_file(
        self, client, jwt_client_factory, settings, tmp_path
    ):
        from django.core.files.storage import default_storage

        settings.MEDIA_ROOT = tmp_path
        student = StudentFactory()
        product = ProductFactory(student=student)
        client = jwt_client_factory(student.user)

        upload = client.post(
            '/api/products/products/my-products/upload-image/',
            {'image': _png_upload()},
        )

        assert upload.status_code == 201
        url = upload.json()['url']
        file_path = url.split('/media/', 1)[-1]
        assert default_storage.exists(file_path)

        # delete-image only removes files referenced by the seller's product.
        product.image = file_path
        product.save(update_fields=['image'])

        delete = client.delete(
            '/api/products/products/my-products/delete-image/',
            {'image_url': url},
            content_type='application/json',
        )

        assert delete.status_code == 204
        assert not default_storage.exists(file_path)

    def test_upload_requires_a_student_profile(self, api_client, jwt_client_factory):
        customer = CustomUserFactory(user_type='customer')

        resp = jwt_client_factory(customer).post(
            '/api/products/products/my-products/upload-image/',
            {'image': _png_upload()},
        )

        assert resp.status_code == 403


class TestProductCaching:
    SEARCH = '/api/products/products/search/'

    def test_anonymous_search_is_cached(self, client):
        category = CategoryFactory()
        ProductFactory(category=category)

        first = client.get(self.SEARCH, {'category': category.id})
        ProductFactory(category=category)
        second = client.get(self.SEARCH, {'category': category.id})

        assert first.status_code == 200
        assert second.status_code == 200
        assert len(second.json()['results']) == len(first.json()['results']) == 1

    def test_distinct_query_strings_do_not_share_cache_entries(self, client):
        category = CategoryFactory()
        ProductFactory(category=category, title='Headphones')
        ProductFactory(category=category, title='Charger')

        priming = client.get(self.SEARCH, {'q': ['headphones', '']})
        genuine = client.get(self.SEARCH, {'q': 'headphones'})

        assert priming.json()['count'] == 2
        assert genuine.json()['count'] == 1

    def test_authenticated_search_bypasses_the_cache(self, client, jwt_client_factory):
        category = CategoryFactory()
        ProductFactory(category=category)
        client.get(self.SEARCH, {'category': category.id})  # warm the anon entry
        ProductFactory(category=category)

        resp = jwt_client_factory(CustomUserFactory()).get(
            self.SEARCH, {'category': category.id}
        )

        assert resp.status_code == 200
        assert len(resp.json()['results']) == 2

    def test_different_filters_do_not_share_cache_entries(self, client):
        cheap = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=cheap, price=Decimal('10.00'))
        ProductFactory(category=other, price=Decimal('10.00'))

        by_category = client.get(self.SEARCH, {'category': cheap.id})
        by_price = client.get(self.SEARCH, {'max_price': '20.00'})

        assert len(by_category.json()['results']) == 1
        assert len(by_price.json()['results']) == 2

    def test_product_update_invalidates_the_detail_cache(self, client, jwt_client_factory):
        student = StudentFactory()
        product = ProductFactory(student=student, title='Old title')
        detail_url = f'/api/products/products/{product.slug}/'
        assert client.get(detail_url).json()['title'] == 'Old title'

        update = jwt_client_factory(student.user).patch(
            detail_url,
            {'title': 'New title'},
            content_type='application/json',
        )
        assert update.status_code == 200

        assert client.get(detail_url).json()['title'] == 'New title'

    def test_numeric_slug_does_not_share_cache_with_numeric_id(self, client):
        target = ProductFactory(title='Legitimate target')
        impostor = ProductFactory(title='Attacker listing', slug=str(target.id))
        cache.clear()

        # Prime the slug cache for the product whose slug equals target.id.
        slug_response = client.get(f'/api/products/products/slug/{impostor.slug}/')
        assert slug_response.status_code == 200
        assert slug_response.json()['id'] == impostor.id

        # The numeric detail route must still resolve the target product by id.
        id_response = client.get(f'/api/products/products/{target.id}/')
        assert id_response.status_code == 200
        assert id_response.json()['id'] == target.id

    def test_deactivated_product_is_not_served_from_a_stale_detail_cache(self, client):
        product = ProductFactory()
        id_url = f'/api/products/products/{product.id}/'
        slug_url = f'/api/products/products/slug/{product.slug}/'
        assert client.get(id_url).status_code == 200
        assert client.get(slug_url).status_code == 200

        # Deactivate behind the view's back so no invalidation runs: only the
        # visibility re-check can refuse the stale cached payloads.
        Product.objects.filter(pk=product.pk).update(is_active=False)

        assert client.get(id_url).status_code == 404
        assert client.get(slug_url).status_code == 404


class TestProductSearchCategoryValidation:
    SEARCH = '/api/products/products/search/'

    @pytest.mark.parametrize('category', [2**31, 10**30])
    def test_out_of_range_category_returns_400(self, client, category):
        resp = client.get(self.SEARCH, {'category': category})

        assert resp.status_code == 400
        body = resp.content.decode()
        assert 'Traceback' not in body
        assert 'OverflowError' not in body

    def test_non_integer_category_returns_400(self, client):
        resp = client.get(self.SEARCH, {'category': 'not-a-number'})

        assert resp.status_code == 400

    def test_in_range_category_still_filters(self, client):
        matching = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=matching, title='Matching product')
        ProductFactory(category=other, title='Other product')

        resp = client.get(self.SEARCH, {'category': matching.id})

        assert resp.status_code == 200
        assert [item['title'] for item in resp.json()['results']] == ['Matching product']
