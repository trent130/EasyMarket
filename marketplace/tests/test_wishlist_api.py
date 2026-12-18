
import pytest

from marketplace.models import WishList
from marketplace.serializers_marketplace import (
    WishListItemSerializer,
)
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


class TestWishListAPI:
    def test_wishlist_item_exposes_seller_user_id(self):
        product = ProductFactory()
        data = WishListItemSerializer(product).data
        assert data['seller_user_id'] == str(product.student.user_id)

    def test_wishlist_list_creates_on_first_access(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/wishlist/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_add_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/wishlist/add/",
            {"product_id": product.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201

    def test_wishlist_add_product_no_auth(self, client):
        resp = client.post("/api/marketplace/wishlist/add/", {"product_id": 1})
        assert resp.status_code == 401

    def test_wishlist_remove_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        wishlist = WishList.objects.get(user=user)
        wishlist.products.add(product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/wishlist/remove/",
            {"product_id": product.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_wishlist_add_by_slug(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/wishlist/{product.slug}/add/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200


class TestWishlistCRUD:
    def test_wishlist_retrieve(self, client):
        user = CustomUserFactory()
        wishlist = WishList.objects.get(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            f"/api/marketplace/wishlist/{wishlist.pk}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_update(self, client):
        user = CustomUserFactory()
        wishlist = WishList.objects.get(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.patch(
            f"/api/marketplace/wishlist/{wishlist.pk}/",
            {"name": "Updated Wishlist"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_destroy(self, client):
        user = CustomUserFactory()
        wishlist = WishList.objects.get(user=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.delete(
            f"/api/marketplace/wishlist/{wishlist.pk}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204


class TestWishlistAddRemoveBySlug:
    def test_add_product_by_slug_success(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/wishlist/{product.slug}/add/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code in (200, 201)

    def test_remove_product_by_slug_success(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        wishlist = WishList.objects.get(user=user)
        wishlist.products.add(product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/wishlist/{product.slug}/remove/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204


class TestWishlistMissingProduct:
    """A missing product slug is a 404, not a 500."""

    def test_check_missing_slug_returns_404(self, jwt_client_factory):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).get(
            '/api/marketplace/wishlist/does-not-exist/check/'
        )

        assert resp.status_code == 404

    def test_add_missing_slug_returns_404(self, jwt_client_factory):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/wishlist/does-not-exist/add/'
        )

        assert resp.status_code == 404

    def test_remove_missing_slug_returns_404(self, jwt_client_factory):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/wishlist/does-not-exist/remove/'
        )

        assert resp.status_code == 404


class TestWishlistMalformedProductId:
    """A non-integer product_id is a 400, not a 500."""

    @pytest.mark.parametrize('product_id', ['abc', [1]])
    def test_add_by_id_returns_400(self, jwt_client_factory, product_id):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/wishlist/add/',
            {'product_id': product_id},
            format='json',
        )

        assert resp.status_code == 400

    @pytest.mark.parametrize('product_id', ['abc', [1]])
    def test_remove_by_id_returns_400(self, jwt_client_factory, product_id):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/wishlist/remove/',
            {'product_id': product_id},
            format='json',
        )

        assert resp.status_code == 400
