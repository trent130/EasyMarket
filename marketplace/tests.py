from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse

from marketplace.models import CartItem, Review, WishList
from marketplace.serializers_marketplace import (
    ReviewSerializer,
    WishListItemSerializer,
)
from marketplace.views_marketplace import ReviewViewSet
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CategoryFactory,
    CustomUserFactory,
    MessageFactory,
    ProductFactory,
    ReactionFactory,
    ReviewFactory,
    StudentFactory,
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


class TestCartAPI:
    def test_add_to_cart(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["action"] == "created"

    def test_add_to_cart_no_auth(self, client):
        resp = client.post("/api/marketplace/cart/add/", {"product_id": 1})
        assert resp.status_code == 401

    def test_add_to_cart_missing_product_id(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/", {},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        assert "product_id" in resp.json()["error"]

    def test_add_to_cart_invalid_quantity(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": -1},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_add_to_cart_insufficient_stock(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 999},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400

    def test_cart_list(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=3)
        resp = client.get(
            "/api/marketplace/cart/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_cart_list_query_count_is_constant(self, client, django_assert_num_queries):
        """Cart items join their product's seller instead of querying per item."""
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        for _ in range(10):
            CartItemFactory(cart=cart, product=ProductFactory())
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + cart + prefetched items (product and seller joined).
        with django_assert_num_queries(3):
            resp = client.get(
                "/api/marketplace/cart/",
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_cart_remove_item(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/cart/{cart.id}/remove_item/",
            {"item_id": item.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_cart_clear(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=2)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            f"/api/marketplace/cart/{cart.id}/clear/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 204

    def test_cart_update_quantity(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 5},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_cart_update_quantity_url_by_name_reaches_action(self, client):
        """The hyphenated route must not be swallowed by the router detail route."""
        user = CustomUserFactory()
        product = ProductFactory()
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        url = reverse('cart-update-quantity')
        assert url == '/api/marketplace/cart/update-quantity/'

        resp = client.post(
            url,
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        assert resp.json()['new_quantity'] == 2

    def test_add_to_cart_counts_reserved_stock_as_unavailable(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, reserved_stock=4)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'insufficient_stock'
        assert body['available_stock'] == 1
        assert body['current_quantity'] == 0
        assert body['requested_quantity'] == 2

        resp = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 1},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 201

    def test_update_quantity_counts_reserved_stock_as_unavailable(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5, reserved_stock=4)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product, quantity=1)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)

        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'insufficient_stock'
        assert body['available_stock'] == 1
        assert body['current_quantity'] == 1
        assert body['requested_quantity'] == 2


class TestCartSelfPurchase:
    """A seller must never be able to buy their own listing."""

    def _own_product(self, user, **kwargs):
        return ProductFactory(student=StudentFactory(user=user), **kwargs)

    def test_add_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        product = self._own_product(user)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 400
        body = resp.json()
        assert body['code'] == 'own_listing'
        assert body['error'] == 'You cannot buy your own listing.'
        assert not CartItem.objects.filter(cart__user=user, product=product).exists()

    def test_add_item_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = self._own_product(user)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert resp.json()['code'] == 'own_listing'
        assert not CartItem.objects.filter(cart=cart, product=product).exists()

    def test_update_quantity_of_own_listing_is_rejected(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = self._own_product(user)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 400
        assert resp.json()['code'] == 'own_listing'
        assert CartItem.objects.get(cart=cart, product=product).quantity == 1

    def test_another_users_listing_is_still_accepted(self, jwt_client_factory):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 201
        assert CartItem.objects.filter(cart__user=user, product=product).exists()


class TestCartIntegrity:
    def _token(self, user):
        from rest_framework_simplejwt.tokens import AccessToken
        return f"Bearer {AccessToken.for_user(user)}"

    def test_adding_same_product_twice_keeps_one_line(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        auth = self._token(user)

        first = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 2},
            HTTP_AUTHORIZATION=auth,
        )
        second = client.post(
            "/api/marketplace/cart/add/",
            {"product_id": product.id, "quantity": 1},
            HTTP_AUTHORIZATION=auth,
        )

        assert first.status_code == 201
        assert second.status_code == 200
        assert second.json()['action'] == 'updated'
        items = CartItem.objects.filter(cart__user=user, product=product)
        assert items.count() == 1
        assert items.get().quantity == 3

    def test_duplicate_cart_line_is_rejected_by_constraint(self):
        cart = CartFactory()
        product = ProductFactory()
        CartItemFactory(cart=cart, product=product)

        with pytest.raises(IntegrityError), transaction.atomic():
            CartItemFactory(cart=cart, product=product)

    def test_update_quantity_persists_new_value(self, client):
        user = CustomUserFactory()
        product = ProductFactory(stock=5)
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart, product=product, quantity=1)

        resp = client.post(
            "/api/marketplace/cart/update-quantity/",
            {"product_id": product.id, "quantity": 3},
            HTTP_AUTHORIZATION=self._token(user),
        )

        assert resp.status_code == 200
        item.refresh_from_db()
        assert item.quantity == 3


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


class TestSearchAPI:
    def test_search_requires_auth(self, client):
        resp = client.get("/api/marketplace/search/", {"q": "test"})
        assert resp.status_code == 401

    def test_search_with_auth(self, client):
        user = CustomUserFactory()
        ProductFactory(title="Searchable Textbook")
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Searchable"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_search_result_exposes_available_stock(self, client):
        user = CustomUserFactory()
        ProductFactory(title="Reserved Textbook", stock=5, reserved_stock=4)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Reserved Textbook"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        products = resp.json()['products']
        assert len(products) == 1
        assert products[0]['available_stock'] == 1

    def test_search_with_filters(self, client):
        user = CustomUserFactory()
        cat = CategoryFactory()
        ProductFactory(title="Filtered Item", price="15.00", category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/search/",
            {"q": "Filtered", "category": cat.id, "min_price": "10", "max_price": "20", "sort_by": "price_asc"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_search_query_count_is_constant(self, client, django_assert_num_queries):
        """Search results join their seller instead of querying per product."""
        user = CustomUserFactory()
        cat = CategoryFactory()
        for i in range(30):
            ProductFactory(title=f"Item {i}", category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + products + price min + price max + category aggregation.
        with django_assert_num_queries(5):
            resp = client.get(
                "/api/marketplace/search/",
                {"q": "Item"},
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_recommendations_query_count_is_constant(
        self, client, django_assert_num_queries
    ):
        """Recommendations join their seller instead of querying per product."""
        user = CustomUserFactory()
        cat = CategoryFactory()
        product = ProductFactory(category=cat)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product)
        for _ in range(10):
            ProductFactory(category=cat)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        # Auth user + user's categories + recommended products.
        with django_assert_num_queries(3):
            resp = client.get(
                "/api/marketplace/recommendations/",
                HTTP_AUTHORIZATION=f"Bearer {token}"
            )
        assert resp.status_code == 200

    def test_recommendations_requires_auth(self, client):
        resp = client.get("/api/marketplace/recommendations/")
        assert resp.status_code == 401

    def test_recommendations_authenticated(self, client):
        user = CustomUserFactory()
        cat = CategoryFactory()
        product = ProductFactory(category=cat)
        cart = CartFactory(user=user)
        CartItemFactory(cart=cart, product=product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/recommendations/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_check_product(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            f"/api/marketplace/wishlist/{product.slug}/check/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200

    def test_wishlist_by_seller(self, client):
        user = CustomUserFactory()
        product = ProductFactory()
        wishlist = WishList.objects.get(user=user)
        wishlist.products.add(product)
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            "/api/marketplace/wishlist/by-seller/",
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert resp.status_code == 200
        for entry in resp.json()["sellers"]:
            assert set(entry["seller"]) == {"id", "username"}


class TestSearchCategoryValidation:
    URL = "/api/marketplace/search/"

    @pytest.mark.parametrize('category', [2**31, 10**30])
    def test_out_of_range_category_returns_400(self, client, category):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": category},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400
        body = resp.content.decode()
        assert 'Traceback' not in body
        assert 'OverflowError' not in body

    def test_non_integer_category_returns_400(self, client):
        user = CustomUserFactory()
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": "not-a-number"},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 400

    def test_in_range_category_still_filters(self, client):
        user = CustomUserFactory()
        matching = CategoryFactory()
        other = CategoryFactory()
        ProductFactory(category=matching, title='Matching product')
        ProductFactory(category=other, title='Other product')
        from rest_framework_simplejwt.tokens import AccessToken
        token = AccessToken.for_user(user)
        resp = client.get(
            self.URL,
            {"category": matching.id},
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert resp.status_code == 200
        assert [item['title'] for item in resp.json()['products']] == ['Matching product']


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


class TestTextbookSearchOrdering:
    """The textbooks dashboard sends sortBy; the contract also allows ordering."""

    URL = '/api/marketplace/textbooks/search/'

    def _textbook(self, **kwargs):
        return ProductFactory(isbn='9780000000099', is_active=True, is_draft=False, **kwargs)

    def _titles(self, response):
        return [row['title'] for row in response.json()['results']]

    def test_ordering_param_sorts_by_price(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'ordering': 'price'})

        assert resp.status_code == 200
        assert self._titles(resp) == ['Cheap', 'Expensive']

    def test_ordering_param_desc(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'ordering': '-price'})

        assert self._titles(resp) == ['Expensive', 'Cheap']

    def test_sort_by_frontend_values_are_mapped(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        low = client.get(self.URL, {'sortBy': 'price-low'})
        high = client.get(self.URL, {'sortBy': 'price-high'})

        assert self._titles(low) == ['Cheap', 'Expensive']
        assert self._titles(high) == ['Expensive', 'Cheap']

    def test_explicit_ordering_wins_over_sort_by(self, client):
        self._textbook(title='Expensive', price=Decimal('90.00'))
        self._textbook(title='Cheap', price=Decimal('10.00'))

        resp = client.get(self.URL, {'sortBy': 'price-low', 'ordering': '-price'})

        assert self._titles(resp) == ['Expensive', 'Cheap']

    def test_invalid_ordering_is_safe(self, client):
        self._textbook(title='One')

        resp = client.get(self.URL, {'ordering': 'student__password'})

        assert resp.status_code == 200
        assert self._titles(resp) == ['One']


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


class TestCartAddItem:
    def _url(self, cart):
        return f'/api/marketplace/cart/{cart.id}/add/'

    def test_merges_a_duplicate_product_into_one_row(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=10)
        CartItemFactory(cart=cart, product=product, quantity=1)

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 200
        assert resp.json()['action'] == 'updated'
        assert CartItem.objects.filter(cart=cart, product=product).count() == 1
        assert CartItem.objects.get(cart=cart, product=product).quantity == 3

    def test_rejects_a_new_item_above_available_stock(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=3, reserved_stock=1)  # 2 available

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 3},
            content_type='application/json',
        )

        assert resp.status_code == 400
        data = resp.json()
        assert data['code'] == 'insufficient_stock'
        assert data['available_stock'] == 2
        assert not CartItem.objects.filter(cart=cart, product=product).exists()

    def test_merge_counts_the_existing_quantity_against_stock(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=3)
        CartItemFactory(cart=cart, product=product, quantity=2)

        resp = jwt_client_factory(user).post(
            self._url(cart),
            {'product': product.id, 'quantity': 2},
            content_type='application/json',
        )

        assert resp.status_code == 400
        data = resp.json()
        assert data['code'] == 'insufficient_stock'
        assert data['current_quantity'] == 2
        assert data['requested_quantity'] == 2
        assert CartItem.objects.get(cart=cart, product=product).quantity == 2

    def test_requires_a_product(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            self._url(cart), {}, content_type='application/json'
        )

        assert resp.status_code == 400
        assert 'product' in resp.json()['error']

    def test_unknown_or_inactive_product_is_404(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        inactive = ProductFactory(is_active=False)

        unknown = jwt_client_factory(user).post(
            self._url(cart),
            {'product': 999999, 'quantity': 1},
            content_type='application/json',
        )
        hidden = jwt_client_factory(user).post(
            self._url(cart),
            {'product': inactive.id, 'quantity': 1},
            content_type='application/json',
        )

        assert unknown.status_code == 404
        assert hidden.status_code == 404

    def test_rejects_non_positive_and_non_numeric_quantity(self, jwt_client_factory):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=10)
        client = jwt_client_factory(user)

        zero = client.post(
            self._url(cart),
            {'product': product.id, 'quantity': 0},
            content_type='application/json',
        )
        garbage = client.post(
            self._url(cart),
            {'product': product.id, 'quantity': 'many'},
            content_type='application/json',
        )

        assert zero.status_code == 400
        assert garbage.status_code == 400

    def test_cannot_add_to_another_users_cart(self, jwt_client_factory):
        owner = CustomUserFactory()
        cart = CartFactory(user=owner)
        product = ProductFactory(stock=10)
        intruder = CustomUserFactory()

        resp = jwt_client_factory(intruder).post(
            self._url(cart),
            {'product': product.id, 'quantity': 1},
            content_type='application/json',
        )

        assert resp.status_code == 404
        assert not CartItem.objects.filter(cart=cart).exists()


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


class TestCartAddInvalidProductId:
    """A malformed product_id is a 400, not a 500."""

    @pytest.mark.parametrize('product_id', ['1 OR 1=1', [1]])
    def test_malformed_product_id_returns_400(self, jwt_client_factory, product_id):
        user = CustomUserFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product_id, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 400


class TestCartMalformedPayloads:
    """Malformed ids and quantities are 400s, never 500s."""

    @pytest.mark.parametrize('quantity', [[1], {'a': 1}])
    def test_add_with_malformed_quantity_returns_400(
        self, jwt_client_factory, quantity
    ):
        user = CustomUserFactory()
        product = ProductFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/add/',
            {'product_id': product.id, 'quantity': quantity},
            format='json',
        )

        assert resp.status_code == 400

    @pytest.mark.parametrize('product', [[1], {'a': 1}])
    def test_add_item_with_malformed_product_returns_400(
        self, jwt_client_factory, product
    ):
        user = CustomUserFactory()
        cart = CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product, 'quantity': 1},
            format='json',
        )

        assert resp.status_code == 400

    def test_add_item_with_malformed_quantity_returns_400(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        cart = CartFactory(user=user)
        product = ProductFactory(stock=5)

        resp = jwt_client_factory(user).post(
            f'/api/marketplace/cart/{cart.id}/add/',
            {'product': product.id, 'quantity': [1]},
            format='json',
        )

        assert resp.status_code == 400

    @pytest.mark.parametrize('product_id', ['abc', [1]])
    def test_update_quantity_with_malformed_product_returns_400(
        self, jwt_client_factory, product_id
    ):
        user = CustomUserFactory()
        CartFactory(user=user)

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product_id, 'quantity': 2},
            format='json',
        )

        assert resp.status_code == 400

    def test_update_quantity_with_malformed_quantity_returns_400(
        self, jwt_client_factory
    ):
        user = CustomUserFactory()
        product = ProductFactory()

        resp = jwt_client_factory(user).post(
            '/api/marketplace/cart/update-quantity/',
            {'product_id': product.id, 'quantity': [1]},
            format='json',
        )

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
