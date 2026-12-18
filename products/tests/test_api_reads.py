
import pytest
from django.core.cache import cache

from tests.factories import (
    CategoryFactory,
    ProductFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


class TestProductReadAPI:
    """Public read endpoints: catalog, detail, search and categories."""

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

        category = CategoryFactory()
        cache.clear()

        response = client.get(f"/api/products/categories/{category.slug}/")

        assert response.status_code == 200
        assert response.json()["slug"] == category.slug

    def test_category_list_excludes_inactive_categories(self, client):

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
