import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from products.models import Category, Product, ProductVariant

# Import models
from users.models import Student

CustomUser = get_user_model()


class CatalogSeedMixin:
    """Seed categories, products and product variants."""

    def create_categories(self):
        """Create product categories"""
        self.stdout.write('Creating categories...')

        categories_data = [
            {
                'name': 'Textbooks',
                'description': 'Academic textbooks for various courses and subjects'
            },
            {
                'name': 'Electronics',
                'description': 'Laptops, phones, tablets, and other electronic devices'
            },
            {
                'name': 'Furniture',
                'description': 'Dorm and apartment furniture, desks, chairs, storage'
            },
            {
                'name': 'Clothing',
                'description': 'Used and new clothing items, university merchandise'
            },
            {
                'name': 'Sports & Recreation',
                'description': 'Sports equipment, gym gear, recreational items'
            },
            {
                'name': 'School Supplies',
                'description': 'Notebooks, pens, calculators, and other school essentials'
            },
            {
                'name': 'Kitchen & Appliances',
                'description': 'Small appliances, cookware, and kitchen essentials'
            }
        ]

        self.categories = []
        for cat_data in categories_data:
            category, created = Category.objects.get_or_create(
                name=cat_data['name'],
                defaults={'description': cat_data['description']}
            )
            self.categories.append(category)

        self.stdout.write(f'Created {len(self.categories)} categories')

    def create_products(self):
        """Create test products"""
        self.stdout.write('Creating products...')

        products_data = [
            # Textbooks
            {
                'title': 'Introduction to Computer Science (10th Edition)',
                'description': 'Comprehensive textbook for CS101. Excellent condition, minimal highlighting. Perfect for beginners learning programming fundamentals.',
                'price': Decimal('89.99'),
                'category': 0,  # Textbooks
                'condition': 'like_new',
                'stock': 1,
                'student_index': 0,  # John Doe
                'featured': True
            },
            {
                'title': 'Calculus: Early Transcendentals',
                'description': 'Essential calculus textbook for engineering and math students. Some wear but all pages intact.',
                'price': Decimal('125.50'),
                'category': 0,  # Textbooks
                'condition': 'good',
                'stock': 1,
                'student_index': 2,  # Mike Wilson
                'featured': False
            },
            {
                'title': 'Principles of Economics (8th Edition)',
                'description': 'Microeconomics and macroeconomics fundamentals. Great for business students.',
                'price': Decimal('95.00'),
                'category': 0,  # Textbooks
                'condition': 'good',
                'stock': 2,
                'student_index': 1,  # Jane Smith
                'featured': True
            },

            # Electronics
            {
                'title': 'MacBook Pro 13" 2020 (M1 Chip)',
                'description': '8GB RAM, 256GB SSD. Excellent condition, barely used. Includes original charger and box.',
                'price': Decimal('899.99'),
                'category': 1,  # Electronics
                'condition': 'like_new',
                'stock': 1,
                'student_index': 0,  # John Doe
                'featured': True
            },
            {
                'title': 'iPad Air (4th Generation)',
                'description': '64GB WiFi model in space gray. Perfect for note-taking and digital art.',
                'price': Decimal('450.00'),
                'category': 1,  # Electronics
                'condition': 'good',
                'stock': 1,
                'student_index': 3,  # Sarah Brown
                'featured': False
            },
            {
                'title': 'iPhone 12 - 128GB',
                'description': 'Unlocked, excellent condition. Screen protector applied since day one.',
                'price': Decimal('520.00'),
                'category': 1,  # Electronics
                'condition': 'like_new',
                'stock': 1,
                'student_index': 4,  # Alex Johnson
                'featured': False
            },

            # Furniture
            {
                'title': 'IKEA Desk with Drawers',
                'description': 'White desk perfect for dorm room. Some minor scratches but very functional.',
                'price': Decimal('75.00'),
                'category': 2,  # Furniture
                'condition': 'good',
                'stock': 1,
                'student_index': 2,  # Mike Wilson
                'featured': False
            },
            {
                'title': 'Ergonomic Office Chair',
                'description': 'Comfortable chair for long study sessions. Adjustable height and lumbar support.',
                'price': Decimal('120.00'),
                'category': 2,  # Furniture
                'condition': 'good',
                'stock': 1,
                'student_index': 1,  # Jane Smith
                'featured': False
            },

            # Clothing
            {
                'title': 'University Hoodie - Large',
                'description': 'Official university merchandise. Navy blue, size Large. Worn a few times.',
                'price': Decimal('35.00'),
                'category': 3,  # Clothing
                'condition': 'like_new',
                'stock': 3,
                'student_index': 0,  # John Doe
                'featured': False
            },
            {
                'title': 'Winter Jacket - Medium',
                'description': 'Warm winter jacket, perfect for cold campus walks. Black, size Medium.',
                'price': Decimal('60.00'),
                'category': 3,  # Clothing
                'condition': 'good',
                'stock': 1,
                'student_index': 3,  # Sarah Brown
                'featured': False
            },

            # Sports & Recreation
            {
                'title': 'Tennis Racket with Case',
                'description': 'Wilson tennis racket in great condition. Includes protective case.',
                'price': Decimal('45.00'),
                'category': 4,  # Sports & Recreation
                'condition': 'good',
                'stock': 1,
                'student_index': 4,  # Alex Johnson
                'featured': False
            },
            {
                'title': 'Yoga Mat - Premium',
                'description': 'High-quality yoga mat, barely used. Perfect for dorm room workouts.',
                'price': Decimal('25.00'),
                'category': 4,  # Sports & Recreation
                'condition': 'like_new',
                'stock': 2,
                'student_index': 3,  # Sarah Brown
                'featured': False
            },

            # School Supplies
            {
                'title': 'Scientific Calculator - TI-84 Plus',
                'description': 'Essential calculator for math and science courses. Excellent condition.',
                'price': Decimal('85.00'),
                'category': 5,  # School Supplies
                'condition': 'like_new',
                'stock': 1,
                'student_index': 2,  # Mike Wilson
                'featured': True
            },
            {
                'title': 'Art Supply Set',
                'description': 'Complete set of colored pencils, markers, and sketchbooks. Perfect for art students.',
                'price': Decimal('40.00'),
                'category': 5,  # School Supplies
                'condition': 'new',
                'stock': 1,
                'student_index': 3,  # Sarah Brown
                'featured': False
            },

            # Kitchen & Appliances
            {
                'title': 'Mini Fridge - Compact',
                'description': 'Perfect for dorm room. Energy efficient and quiet operation.',
                'price': Decimal('150.00'),
                'category': 6,  # Kitchen & Appliances
                'condition': 'good',
                'stock': 1,
                'student_index': 1,  # Jane Smith
                'featured': False
            },
            {
                'title': 'Coffee Maker - Single Serve',
                'description': 'Keurig-compatible single serve coffee maker. Essential for early morning classes.',
                'price': Decimal('65.00'),
                'category': 6,  # Kitchen & Appliances
                'condition': 'like_new',
                'stock': 1,
                'student_index': 0,  # John Doe
                'featured': False
            }
        ]

        self.products = []
        for product_data in products_data:
            # Get the student who owns this product
            student_user = self.students[product_data['student_index']]
            student_profile = Student.objects.get(user=student_user)

            product, created = Product.objects.get_or_create(
                title=product_data['title'],
                student=student_profile,
                defaults={
                    'description': product_data['description'],
                    'price': product_data['price'],
                    'category': self.categories[product_data['category']],
                    'condition': product_data['condition'],
                    'stock': product_data['stock'],
                    'featured': product_data['featured'],
                    'created_at': timezone.now() - timedelta(days=random.randint(1, 30))
                }
            )
            self.products.append(product)

        self.stdout.write(f'Created {len(self.products)} products')

    def create_product_variants(self):
        """Create product variants for some products"""
        self.stdout.write('Creating product variants...')

        # Add variants for the university hoodie (different sizes)
        hoodie_product = None
        for product in self.products:
            if 'University Hoodie' in product.title:
                hoodie_product = product
                break

        if hoodie_product:
            variants_data = [
                {'name': 'Small', 'sku': 'UNI-HOODIE-S', 'price_adjustment': Decimal('-5.00'), 'stock': 2},
                {'name': 'Medium', 'sku': 'UNI-HOODIE-M', 'price_adjustment': Decimal('0.00'), 'stock': 3},
                {'name': 'Large', 'sku': 'UNI-HOODIE-L', 'price_adjustment': Decimal('0.00'), 'stock': 1},
                {'name': 'X-Large', 'sku': 'UNI-HOODIE-XL', 'price_adjustment': Decimal('5.00'), 'stock': 1},
            ]

            for variant_data in variants_data:
                variant, created = ProductVariant.objects.get_or_create(
                    sku=variant_data['sku'],
                    defaults={
                        'name': variant_data['name'],
                        'price_adjustment': variant_data['price_adjustment'],
                        'stock': variant_data['stock']
                    }
                )
                hoodie_product.variants.add(variant)

        self.stdout.write('Created product variants')
