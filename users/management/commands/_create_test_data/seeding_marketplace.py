import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from marketplace.models import Cart, CartItem, Review, WishList

# Import models

CustomUser = get_user_model()


class MarketplaceSeedMixin:
    """Seed carts, wishlists and reviews."""

    def create_marketplace_data(self):
        """Create marketplace data like carts, wishlists, and reviews"""
        self.stdout.write('Creating marketplace data...')

        # Create carts for some users
        for user in self.students[:3]:  # First 3 students get carts
            cart, created = Cart.objects.get_or_create(
                user=user,
                defaults={'slug': f'cart-{user.username}'}
            )

            # Add some random products to cart
            available_products = random.sample(self.products, min(3, len(self.products)))
            for product in available_products:
                if random.choice([True, False]):  # 50% chance to add to cart
                    CartItem.objects.create(
                        cart=cart,
                        product=product,
                        quantity=random.randint(1, 2)
                    )

        # Create wishlists for some users
        for user in self.students:
            wishlist, created = WishList.objects.get_or_create(user=user)

            # Add some random products to wishlist
            available_products = random.sample(self.products, min(4, len(self.products)))
            for product in available_products:
                if random.choice([True, False]):  # 50% chance to add to wishlist
                    wishlist.products.add(product)

        # Create reviews for some products
        review_data = [
            {
                'product_index': 0,  # CS Textbook
                'reviewer_index': 1,  # Jane Smith
                'rating': 5,
                'comment': 'Excellent textbook! Really helped me understand the fundamentals of computer science.'
            },
            {
                'product_index': 3,  # MacBook Pro
                'reviewer_index': 2,  # Mike Wilson
                'rating': 5,
                'comment': 'Amazing laptop, exactly as described. Fast shipping and great communication from seller.'
            },
            {
                'product_index': 12,  # Calculator
                'reviewer_index': 4,  # Alex Johnson
                'rating': 4,
                'comment': 'Good calculator, works perfectly. Minor scratches but doesn\'t affect functionality.'
            },
            {
                'product_index': 1,  # Calculus book
                'reviewer_index': 0,  # John Doe
                'rating': 4,
                'comment': 'Helpful book for calculus class. Some highlighting but still very readable.'
            }
        ]

        for review_info in review_data:
            Review.objects.get_or_create(
                product=self.products[review_info['product_index']],
                reviewer=self.students[review_info['reviewer_index']],
                defaults={
                    'rating': review_info['rating'],
                    'comment': review_info['comment'],
                    'timestamp': timezone.now() - timedelta(days=random.randint(1, 15))
                }
            )

        self.stdout.write('Created marketplace data (carts, wishlists, reviews)')
