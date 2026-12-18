import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from orders.models import Order, OrderItem, ShippingAddress

# Import models

CustomUser = get_user_model()


class OrderSeedMixin:
    """Seed shipping addresses and orders."""

    def create_orders(self):
        """Create test orders"""
        self.stdout.write('Creating orders...')

        # Create shipping addresses for customers
        shipping_addresses = []
        address_data = [
            {
                'user_index': 0,  # First customer
                'first_name': 'Robert',
                'last_name': 'Davis',
                'email': 'customer1@example.com',
                'phone': '555-123-4567',
                'address': '123 Main Street, Apt 4B',
                'city': 'College Town',
                'postal_code': '12345'
            },
            {
                'user_index': 1,  # Second customer
                'first_name': 'Emily',
                'last_name': 'Taylor',
                'email': 'customer2@example.com',
                'phone': '555-987-6543',
                'address': '456 University Ave',
                'city': 'College Town',
                'postal_code': '12346'
            }
        ]

        for addr_data in address_data:
            address = ShippingAddress.objects.create(
                user=self.customers[addr_data['user_index']],
                first_name=addr_data['first_name'],
                last_name=addr_data['last_name'],
                email=addr_data['email'],
                phone=addr_data['phone'],
                address=addr_data['address'],
                city=addr_data['city'],
                postal_code=addr_data['postal_code'],
                is_default=True
            )
            shipping_addresses.append(address)

        # Create orders
        orders_data = [
            {
                'user_index': 0,  # First customer
                'address_index': 0,
                'status': 'delivered',
                'payment_method': 'MPESA',
                'payment_status': True,
                'products': [
                    {'product_index': 0, 'quantity': 1},  # CS Textbook
                    {'product_index': 13, 'quantity': 1}  # Art Supply Set
                ],
                'days_ago': 10
            },
            {
                'user_index': 1,  # Second customer
                'address_index': 1,
                'status': 'shipped',
                'payment_method': 'CASH',
                'payment_status': False,
                'products': [
                    {'product_index': 6, 'quantity': 1},  # IKEA Desk
                    {'product_index': 11, 'quantity': 2}  # Yoga Mat
                ],
                'days_ago': 3
            },
            {
                'user_index': 0,  # First customer again
                'address_index': 0,
                'status': 'processing',
                'payment_method': 'MPESA',
                'payment_status': True,
                'products': [
                    {'product_index': 4, 'quantity': 1}  # iPad Air
                ],
                'days_ago': 1
            }
        ]

        self.orders = []
        for order_data in orders_data:
            # Calculate total amount
            total_amount = Decimal('0.00')
            for item in order_data['products']:
                product = self.products[item['product_index']]
                total_amount += product.price * item['quantity']

            order = Order.objects.create(
                user=self.customers[order_data['user_index']],
                reference=f"ORD-{random.randint(100000, 999999)}",
                shipping_address=shipping_addresses[order_data['address_index']],
                total_amount=total_amount,
                status=order_data['status'],
                payment_method=order_data['payment_method'],
                payment_status=order_data['payment_status'],
                notes='Test order created by fixture',
                created_at=timezone.now() - timedelta(days=order_data['days_ago'])
            )

            # Create order items
            for item in order_data['products']:
                product = self.products[item['product_index']]
                OrderItem.objects.create(
                    order=order,
                    product=product,
                    quantity=item['quantity'],
                    price=product.price
                )

            self.orders.append(order)

        self.stdout.write(f'Created {len(self.orders)} orders with items')
