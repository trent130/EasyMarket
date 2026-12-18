
import pytest

from products.models import Product
from tests.factories import (
    CategoryFactory,
    CustomUserFactory,
    ProductFactory,
    ProductVariantFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestProductAPI:
    """Seller-facing endpoints: auth guards, CRUD, drafts and images."""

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
