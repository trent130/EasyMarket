
import pytest

from marketplace.models import CartItem, Review, WishList
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    ProductFactory,
    ReviewFactory,
)

pytestmark = pytest.mark.django_db


class TestTextbookOwnerChecks:
    def test_role_admin_without_staff_can_update_any_textbook(self, jwt_client_factory):
        product = ProductFactory(
            isbn='9780000000123', is_active=True, is_draft=False
        )
        admin = CustomUserFactory(user_type='admin', is_staff=False)

        resp = jwt_client_factory(admin).patch(
            f'/api/marketplace/textbooks/{product.isbn}/',
            {'title': 'Renamed by admin'},
            content_type='application/json',
        )

        assert resp.status_code == 200
        product.refresh_from_db()
        assert product.title == 'Renamed by admin'

    def test_student_cannot_update_another_sellers_textbook(self, jwt_client_factory):
        product = ProductFactory(
            isbn='9780000000124', is_active=True, is_draft=False
        )
        other = CustomUserFactory(user_type='student')

        resp = jwt_client_factory(other).patch(
            f'/api/marketplace/textbooks/{product.isbn}/',
            {'title': 'Hijacked'},
            content_type='application/json',
        )

        assert resp.status_code in (403, 404)
        product.refresh_from_db()
        assert product.title != 'Hijacked'


class TestDraftIsolation:
    """Another seller's draft is treated as not found by buyer-facing paths.

    Drafts keep ``is_active=True`` (see ``ProductDraftSerializer``), so a
    lookup that filters on ``is_active`` alone still resolves them. Every
    client-supplied product id/slug must go through ``Product.objects.visible()``.
    """

    def _draft(self):
        return ProductFactory(is_draft=True)

    def test_cart_add_rejects_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            '/api/marketplace/cart/add/',
            {'product_id': draft.id, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 404
        assert not CartItem.objects.filter(cart__user=buyer, product=draft).exists()

    def test_cart_add_item_rejects_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        cart = CartFactory(user=buyer)
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': draft.id, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 404
        assert not CartItem.objects.filter(cart=cart, product=draft).exists()

    def test_cart_update_quantity_rejects_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        cart = CartFactory(user=buyer)
        draft = self._draft()
        item = CartItemFactory(cart=cart, product=draft, quantity=1)

        resp = jwt_client_factory(buyer).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': draft.id, 'quantity': 5},
            format='json',
        )

        assert resp.status_code == 404
        item.refresh_from_db()
        assert item.quantity == 1

    def test_wishlist_add_rejects_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            '/api/marketplace/wishlist/add/',
            {'product_id': draft.id},
            format='json',
        )

        assert resp.status_code == 404
        assert not WishList.objects.get(user=buyer).products.filter(id=draft.id).exists()

    def test_wishlist_add_by_slug_rejects_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            f'/api/marketplace/wishlist/{draft.slug}/add/'
        )

        assert resp.status_code == 404
        assert not WishList.objects.get(user=buyer).products.filter(id=draft.id).exists()

    def test_wishlist_remove_hides_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()
        wishlist = WishList.objects.get(user=buyer)
        wishlist.products.add(draft)

        resp = jwt_client_factory(buyer).post(
            '/api/marketplace/wishlist/remove/',
            {'product_id': draft.id},
            format='json',
        )

        assert resp.status_code == 404
        assert wishlist.products.filter(id=draft.id).exists()

    def test_wishlist_check_by_slug_hides_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()
        WishList.objects.get(user=buyer).products.add(draft)

        resp = jwt_client_factory(buyer).get(
            f'/api/marketplace/wishlist/{draft.slug}/check/'
        )

        assert resp.status_code == 404

    def test_wishlist_create_does_not_attach_draft(self, jwt_client_factory):
        buyer = CustomUserFactory()
        WishList.objects.filter(user=buyer).delete()
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            '/api/marketplace/wishlist/',
            {'product_ids': [draft.id]},
            format='json',
        )

        assert resp.status_code == 201
        assert not WishList.objects.get(user=buyer).products.filter(id=draft.id).exists()

    def test_review_on_draft_is_rejected(self, jwt_client_factory):
        buyer = CustomUserFactory()
        draft = self._draft()

        resp = jwt_client_factory(buyer).post(
            f'/api/marketplace/products/{draft.id}/reviews/',
            {'product': draft.id, 'rating': 5},
            format='json',
        )

        assert resp.status_code == 400
        assert not Review.objects.filter(product=draft).exists()

    def test_anonymous_feed_hides_draft_reviews(self, api_client):
        draft = self._draft()
        ReviewFactory(product=draft, reviewer=CustomUserFactory())

        resp = api_client.get(f'/api/marketplace/products/{draft.id}/reviews/')

        assert resp.status_code == 200
        assert resp.json()['count'] == 0
        assert resp.json()['results'] == []

    def test_visible_product_still_works(self, jwt_client_factory):
        buyer = CustomUserFactory()
        product = ProductFactory()
        client = jwt_client_factory(buyer)

        cart = client.post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': 1},
            format='json',
        )
        wishlist = client.post(
            '/api/marketplace/wishlist/add/',
            {'product_id': product.id},
            format='json',
        )
        review = client.post(
            f'/api/marketplace/products/{product.id}/reviews/',
            {'product': product.id, 'rating': 5},
            format='json',
        )

        assert cart.status_code == 201
        assert wishlist.status_code == 201
        assert review.status_code == 201
