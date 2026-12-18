import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from payment.models import Transaction

# Import models

CustomUser = get_user_model()


class PaymentSeedMixin:
    """Seed payment transactions."""

    def create_transactions(self):
        """Create test payment transactions"""
        self.stdout.write('Creating transactions...')

        transactions_data = [
            {
                'user_index': 0,  # First customer
                'amount': Decimal('129.99'),
                'phone_number': '254712345678',
                'status': 'completed',
                'payment_method': 'MPESA',
                'days_ago': 10
            },
            {
                'user_index': 0,  # First customer
                'amount': Decimal('450.00'),
                'phone_number': '254712345678',
                'status': 'completed',
                'payment_method': 'MPESA',
                'days_ago': 1
            },
            {
                'user_index': 1,  # Second customer
                'amount': Decimal('170.00'),
                'phone_number': '254798765432',
                'status': 'pending',
                'payment_method': 'CASH',
                'days_ago': 3
            }
        ]

        for trans_data in transactions_data:
            Transaction.objects.create(
                transaction_id=f"TXN-{random.randint(1000000, 9999999)}",
                merchant_request_id=f"MR-{random.randint(100000, 999999)}",
                payment_method=trans_data['payment_method'],
                user=self.customers[trans_data['user_index']],
                amount=trans_data['amount'],
                phone_number=trans_data['phone_number'],
                reference=f"REF-{random.randint(100000, 999999)}",
                description='Payment for marketplace order',
                checkout_request_id=f"CR-{random.randint(100000, 999999)}",
                status=trans_data['status'],
                timestamp=timezone.now() - timedelta(days=trans_data['days_ago'])
            )

        self.stdout.write(f'Created {len(transactions_data)} transactions')
