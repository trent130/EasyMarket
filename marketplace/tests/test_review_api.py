
import pytest
from django.db import IntegrityError

from marketplace.serializers_marketplace import (
    ReviewSerializer,
)
from marketplace.views_marketplace import ReviewViewSet
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
    ReviewFactory,
)

pytestmark = pytest.mark.django_db


class TestReviewAPI:
    def test_create_review_requires_auth(self, client):
        resp = client.post("/api/marketplace/reviews/", {"rating": 5})
        assert resp.status_code == 401

    def test_create_review(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/reviews/",
            {"product": product.id, "rating": 5, "comment": "Great!"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201

    def test_list_reviews(self, client):
        user = CustomUserFactory()
        ReviewFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/reviews/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_update_review(self, client):
        user = CustomUserFactory()
        review = ReviewFactory(reviewer=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.patch(
            f"/api/marketplace/reviews/{review.pk}/",
            {"comment": "Updated review"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_delete_review(self, client):
        user = CustomUserFactory()
        review = ReviewFactory(reviewer=user)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.delete(
            f"/api/marketplace/reviews/{review.pk}/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_product_feed_filters_and_exposes_created_at(self, client):
        product = ProductFactory(is_active=True)
        ReviewFactory(product=product, rating=2)
        high = ReviewFactory(product=product, rating=5)
        ReviewFactory(rating=5)  # another product

        resp = client.get(
            '/api/marketplace/reviews/',
            {'productId': product.id, 'minRating': 4},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body['count'] == 1
        row = body['results'][0]
        assert row['id'] == high.id
        assert row['created_at']
        assert row['timestamp']  # kept for existing clients

    def test_feed_filters_by_user_rating_range_and_page_size(self, client):
        product = ProductFactory(is_active=True)
        reviewer = CustomUserFactory()
        ReviewFactory(product=product, reviewer=reviewer, rating=3)
        ReviewFactory(product=product, rating=1)

        by_user = client.get(
            '/api/marketplace/reviews/',
            {'productId': product.id, 'userId': str(reviewer.id)},
        )
        sized = client.get(
            '/api/marketplace/reviews/',
            {'productId': product.id, 'pageSize': 1},
        )

        assert by_user.status_code == 200, by_user.content
        assert sized.status_code == 200, sized.content
        assert by_user.json()['count'] == 1
        assert by_user.json()['results'][0]['reviewer']['id'] == str(reviewer.id)
        assert sized.json()['count'] == 2
        assert len(sized.json()['results']) == 1

    def test_feed_rejects_non_numeric_filters(self, client):
        resp = client.get('/api/marketplace/reviews/', {'productId': 'nope'})

        assert resp.status_code == 400


class TestReviewRules:
    """One review per buyer per product; sellers cannot review their own."""

    URL = '/api/marketplace/reviews/'

    def _post(self, client, product, rating=5):
        return client.post(
            self.URL,
            {'product': product.id, 'rating': rating},
            format='json',
        )

    def test_second_review_by_same_buyer_returns_400(self, jwt_client_factory):
        user = CustomUserFactory()
        product = ProductFactory()
        client = jwt_client_factory(user)

        first = self._post(client, product)
        second = self._post(client, product, rating=4)

        assert first.status_code == 201
        assert second.status_code == 400
        assert 'already reviewed' in str(second.json())

    def test_seller_cannot_review_own_product(self, jwt_client_factory):
        product = ProductFactory()
        seller = product.student.user

        resp = self._post(jwt_client_factory(seller), product)

        assert resp.status_code == 400
        assert 'own product' in str(resp.json())

    def test_other_buyer_can_review(self, jwt_client_factory):
        product = ProductFactory()
        buyer = CustomUserFactory()

        resp = self._post(jwt_client_factory(buyer), product)

        assert resp.status_code == 201

    def test_patch_onto_already_reviewed_product_returns_400(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        first = ProductFactory()
        second = ProductFactory()
        ReviewFactory(product=second, reviewer=user)
        review = ReviewFactory(product=first, reviewer=user)

        resp = jwt_client_factory(user).patch(
            f'{self.URL}{review.id}/',
            {'product': second.id},
            format='json',
        )

        assert resp.status_code == 400
        review.refresh_from_db()
        assert review.product_id == first.id

    def test_patch_onto_own_product_returns_400(self, jwt_client_factory):
        product = ProductFactory()
        seller = product.student.user
        review = ReviewFactory(reviewer=seller)

        resp = jwt_client_factory(seller).patch(
            f'{self.URL}{review.id}/',
            {'product': product.id},
            format='json',
        )

        assert resp.status_code == 400
        review.refresh_from_db()
        assert review.product_id != product.id

    def test_create_race_on_unique_constraint_returns_400(
        self, jwt_client_factory, monkeypatch
    ):
        user = CustomUserFactory()
        product = ProductFactory()
        ReviewFactory(product=product, reviewer=user)
        # Simulate the TOCTOU window: the pre-save check passes, then the
        # insert collides with the UNIQUE constraint.
        monkeypatch.setattr(
            ReviewSerializer, 'validate', lambda self, attrs: attrs
        )

        resp = self._post(jwt_client_factory(user), product)

        assert resp.status_code == 400

    def test_patch_race_on_unique_constraint_returns_400(
        self, jwt_client_factory, monkeypatch
    ):
        user = CustomUserFactory()
        first = ProductFactory()
        second = ProductFactory()
        ReviewFactory(product=second, reviewer=user)
        review = ReviewFactory(product=first, reviewer=user)
        monkeypatch.setattr(
            ReviewSerializer, 'validate', lambda self, attrs: attrs
        )

        resp = jwt_client_factory(user).patch(
            f'{self.URL}{review.id}/',
            {'product': second.id},
            format='json',
        )

        assert resp.status_code == 400

    def test_non_duplicate_integrity_error_is_not_mislabelled(self):
        product = ProductFactory()
        # No reviewer: save() violates NOT NULL, which has nothing to do
        # with the duplicate-review rule.
        serializer = ReviewSerializer(data={'product': product.id, 'rating': 5})
        assert serializer.is_valid(), serializer.errors

        with pytest.raises(IntegrityError):
            ReviewViewSet._save_with_integrity_guard(serializer)
