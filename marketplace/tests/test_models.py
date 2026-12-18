from decimal import Decimal

import pytest
from django.db import IntegrityError

from marketplace.models import WishList
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CustomUserFactory,
    MessageFactory,
    ProductFactory,
    ReactionFactory,
    ReviewFactory,
)

pytestmark = pytest.mark.django_db


class TestMessage:
    def test_str(self):
        msg = MessageFactory()
        assert msg.user.username in str(msg)

    def test_default_unread(self):
        msg = MessageFactory()
        assert msg.read is False

    def test_mark_as_read(self):
        msg = MessageFactory()
        msg.read = True
        msg.save()
        assert msg.read is True


class TestReaction:
    def test_str(self):
        reaction = ReactionFactory(reaction_type='like')
        assert "like" in str(reaction)


class TestReview:
    def test_str(self):
        review = ReviewFactory(rating=4)
        assert str(review) == f"Review for {review.product.title} by {review.reviewer.username}"

    def test_unique_reviewer_per_product(self):
        product = ProductFactory()
        reviewer = CustomUserFactory()
        ReviewFactory(product=product, reviewer=reviewer)
        with pytest.raises(IntegrityError):
            ReviewFactory(product=product, reviewer=reviewer)

    def test_different_reviewer_allowed(self):
        product = ProductFactory()
        r1 = CustomUserFactory()
        r2 = CustomUserFactory()
        ReviewFactory(product=product, reviewer=r1)
        ReviewFactory(product=product, reviewer=r2)

    def test_rating_below_min_rejected(self):
        review = ReviewFactory.build(rating=0)
        with pytest.raises(Exception):
            review.full_clean()

    def test_rating_above_max_rejected(self):
        review = ReviewFactory.build(rating=6)
        with pytest.raises(Exception):
            review.full_clean()


class TestCart:
    def test_total_items_empty(self):
        cart = CartFactory()
        assert cart.total_items() == 0

    def test_total_items_with_products(self):
        cart = CartFactory()
        CartItemFactory(cart=cart, quantity=2)
        CartItemFactory(cart=cart, quantity=3)
        assert cart.total_items() == 5

    def test_total_price_empty(self):
        cart = CartFactory()
        assert cart.total_price() == Decimal("0.00")

    def test_total_price_with_items(self):
        cart = CartFactory()
        p1 = ProductFactory(price=Decimal("50.00"))
        p2 = ProductFactory(price=Decimal("100.00"))
        CartItemFactory(cart=cart, product=p1, quantity=2)
        CartItemFactory(cart=cart, product=p2, quantity=1)
        assert cart.total_price() == Decimal("200.00")

    def test_slug_generated(self):
        cart = CartFactory()
        assert cart.slug is not None
        assert len(cart.slug) > 0


class TestCartItem:
    def test_total_price(self):
        product = ProductFactory(price=Decimal("25.00"))
        item = CartItemFactory(product=product, quantity=3)
        assert item.total_price() == Decimal("75.00")

    def test_total_price_single(self):
        product = ProductFactory(price=Decimal("99.99"))
        item = CartItemFactory(product=product, quantity=1)
        assert item.total_price() == Decimal("99.99")


class TestWishList:
    def test_auto_created_on_user_create(self):
        user = CustomUserFactory()
        assert WishList.objects.filter(user=user).exists()

    def test_str(self):
        user = CustomUserFactory()
        wishlist = WishList.objects.get(user=user)
        assert str(wishlist) == f"{user.username}'s wishlist"
