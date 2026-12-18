
from django.contrib.auth import get_user_model

from marketplace.models import Cart, CartItem, Review, WishList
from orders.models import Order, OrderItem, Refund, ShippingAddress
from payment.models import PaymentAuditLog, Transaction
from products.models import Category, Product, ProductVariant

# Import models
from users.models import Student, UserProfile

CustomUser = get_user_model()


class ClearDataMixin:
    """Delete the seeded rows in reverse dependency order."""

    def clear_data(self):
        """Clear existing test data"""
        self.stdout.write('Clearing existing data...')

        # Clear in reverse dependency order
        PaymentAuditLog.objects.all().delete()
        Refund.objects.all().delete()
        Transaction.objects.all().delete()
        OrderItem.objects.all().delete()
        Order.objects.all().delete()
        ShippingAddress.objects.all().delete()
        Review.objects.all().delete()
        CartItem.objects.all().delete()
        Cart.objects.all().delete()
        WishList.objects.all().delete()
        ProductVariant.objects.all().delete()
        Product.objects.all().delete()
        Category.objects.all().delete()
        Student.objects.all().delete()
        UserProfile.objects.all().delete()
        CustomUser.objects.all().delete()

        self.stdout.write(self.style.SUCCESS('Data cleared successfully'))
