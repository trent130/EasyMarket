
import pytest

from marketplace.models import Review
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
    ReviewFactory,
)

from .helpers import (
    _auth,
    _seller,
)

pytestmark = pytest.mark.django_db


class TestReviewViewSetAuthorization:
    def _review(self):
        seller_user, seller = _seller()
        reviewer = CustomUserFactory()
        product = ProductFactory(student=seller)
        return ReviewFactory(product=product, reviewer=reviewer), reviewer, seller_user

    def test_author_can_update(self, client):
        review, reviewer, _ = self._review()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Updated'},
            content_type='application/json',
            **_auth(reviewer),
        )
        assert resp.status_code == 200
        review.refresh_from_db()
        assert review.comment == 'Updated'

    def test_author_can_delete(self, client):
        review, reviewer, _ = self._review()
        resp = client.delete(
            f'/api/marketplace/reviews/{review.pk}/', **_auth(reviewer)
        )
        assert resp.status_code == 204
        assert not Review.objects.filter(pk=review.pk).exists()

    def test_product_seller_cannot_update_review(self, client):
        review, _, seller_user = self._review()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Seller edit'},
            content_type='application/json',
            **_auth(seller_user),
        )
        assert resp.status_code == 403
        review.refresh_from_db()
        assert review.comment != 'Seller edit'

    def test_product_seller_cannot_delete_review(self, client):
        review, _, seller_user = self._review()
        resp = client.delete(
            f'/api/marketplace/reviews/{review.pk}/', **_auth(seller_user)
        )
        assert resp.status_code == 403
        assert Review.objects.filter(pk=review.pk).exists()

    def test_unrelated_user_gets_not_found(self, client):
        review, _, _ = self._review()
        outsider = CustomUserFactory()
        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Outsider edit'},
            content_type='application/json',
            **_auth(outsider),
        )
        assert resp.status_code == 404


class TestProductReviewFeed:
    """``/marketplace/products/<id>/reviews/`` lists that product's reviews."""

    def _url(self, product):
        return f'/api/marketplace/products/{product.id}/reviews/'

    def test_lists_the_product_reviews_publicly(self, client):
        product = ProductFactory()
        other = ProductFactory()
        review = ReviewFactory(product=product, reviewer=CustomUserFactory())
        ReviewFactory(product=other, reviewer=CustomUserFactory())

        resp = client.get(self._url(product))

        assert resp.status_code == 200
        assert [row['id'] for row in resp.json()['results']] == [review.id]

    def test_feed_is_paginated(self, client):
        product = ProductFactory()
        for _ in range(12):
            ReviewFactory(product=product, reviewer=CustomUserFactory())

        body = client.get(self._url(product)).json()

        assert body['count'] == 12
        assert len(body['results']) == 10
        assert body['next'] is not None

    def test_mutation_stays_author_only(self, client):
        product = ProductFactory()
        author = CustomUserFactory()
        review = ReviewFactory(product=product, reviewer=author)
        outsider = CustomUserFactory()

        resp = client.patch(
            f'/api/marketplace/reviews/{review.pk}/',
            {'comment': 'Not mine'},
            content_type='application/json',
            **_auth(outsider),
        )

        assert resp.status_code == 404
