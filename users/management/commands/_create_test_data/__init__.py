"""Seed the development database with test data.

This used to be a single ``create_test_data.py`` module. ``Command`` is
composed from one mixin per seeding step and re-exported by the thin
``create_test_data`` command module next to this package, so
``manage.py create_test_data`` keeps working unchanged.
"""

from django.core.management.base import BaseCommand

from .clearing import ClearDataMixin
from .seeding_catalog import CatalogSeedMixin
from .seeding_marketplace import MarketplaceSeedMixin
from .seeding_orders import OrderSeedMixin
from .seeding_payments import PaymentSeedMixin
from .seeding_users import UserSeedMixin


class Command(
    ClearDataMixin,
    UserSeedMixin,
    CatalogSeedMixin,
    MarketplaceSeedMixin,
    OrderSeedMixin,
    PaymentSeedMixin,
    BaseCommand,
):
    help = 'Creates comprehensive test data for development'

    def add_arguments(self, parser):
        parser.add_argument(
            '--clear',
            action='store_true',
            help='Clear existing data before creating new test data',
        )

    def handle(self, *args, **kwargs):
        if kwargs['clear']:
            self.clear_data()

        self.create_users()
        self.create_categories()
        self.create_products()
        self.create_product_variants()
        self.create_marketplace_data()
        self.create_orders()
        self.create_transactions()

        self.stdout.write(self.style.SUCCESS('Successfully created comprehensive test data'))
        self.stdout.write("\nTest accounts available:")
        self.stdout.write("   Admin: admin@example.com / admin123")
        self.stdout.write("   Student: john.doe@student.edu / student123")
        self.stdout.write("   Customer: customer1@example.com / customer123")
