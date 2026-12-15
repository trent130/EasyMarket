from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import Avg, Count
from rest_framework import serializers

from marketplace.models import Review
from users.utils.profiles import require_student_profile

# from django.core.exceptions import ValidationError
# from django.utils.text import slugify
from .models import Category, Product, ProductVariant, paid_sale_aggregates


def paid_sale_stats(product):
    """Return (total_sales, total_revenue, last_sale_date) for a product.

    Prefers the ``with_stats`` annotations; without them (a plain instance)
    it aggregates paid order items in a single query, memoized on the
    instance, so detail responses never fall back to the never-written
    stored columns.
    """
    if hasattr(product, '_total_sales'):
        return (
            product._total_sales or 0,
            product._total_revenue or Decimal('0.00'),
            product._last_sale_date,
        )
    cached = getattr(product, '_paid_sale_stats', None)
    if cached is not None:
        return cached

    from orders.models import OrderItem

    aggregate = OrderItem.objects.filter(
        product=product, order__payment_status=True
    ).aggregate(**paid_sale_aggregates())
    result = (
        aggregate['sales'] or 0,
        aggregate['revenue'] or Decimal('0.00'),
        aggregate['last'],
    )
    product._paid_sale_stats = result
    return result


class CategorySerializer(serializers.ModelSerializer):
    product_count = serializers.IntegerField(source='active_products_count', read_only=True)

    class Meta:
        model = Category
        fields = [
            'id', 'name', 'slug', 'description',
            'image', 'product_count', 'is_active'
        ]
        read_only_fields = ['slug']


class ReviewSerializer(serializers.ModelSerializer):
    reviewer_name = serializers.CharField(source='reviewer.username', read_only=True)

    class Meta:
        model = Review
        fields = [
            'id', 'rating', 'comment', 'reviewer_name',
            'timestamp'
        ]


class ProductVariantSerializer(serializers.ModelSerializer):
    final_price = serializers.SerializerMethodField()
    available_stock = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant
        fields = [
            'id', 'name', 'sku', 'price_adjustment',
            'stock', 'reserved_stock', 'is_active',
            'final_price', 'available_stock'
        ]
        # Reservations are server-side state, never client input.
        read_only_fields = ['reserved_stock']

    def get_final_price(self, obj):
        """
        Return the final price of the product variant, which is the product price + the price adjustment.

        If the product variant is not associated with a product, return the price adjustment only.
        """
        product = obj.products.first()
        if product:
            return float(product.price) + float(obj.price_adjustment)
        return float(obj.price_adjustment)

    def get_available_stock(self, obj):
        """
        Return the available stock of the product variant, which is the total stock minus the reserved stock.

        If the result is negative, return 0.
        """
        return max(0, obj.stock - obj.reserved_stock)


def product_status(product):
    """
    Return the single display status for a product.

    Precedence (first match wins), so overlapping flags resolve deterministically:
      1. 'sold'     - stock == 0: nothing left to buy.
      2. 'draft'    - is_draft: never published.
      3. 'inactive' - not is_active: hidden/deactivated by the seller.
      4. 'active'   - published and available.

    Availability after reservations is exposed separately as ``available_stock``.
    """
    if product.stock == 0:
        return 'sold'
    if product.is_draft:
        return 'draft'
    if not product.is_active:
        return 'inactive'
    return 'active'


class ProductListSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    student_name = serializers.CharField(source='student.user.username', read_only=True)
    # CustomUser id of the seller, for actions (chat) that resolve users by
    # account id rather than by Student profile id.
    seller_user_id = serializers.UUIDField(source='student.user_id', read_only=True)
    average_rating = serializers.FloatField(read_only=True)
    is_wishlisted = serializers.SerializerMethodField()
    available_stock = serializers.IntegerField(read_only=True)
    image_url = serializers.SerializerMethodField()
    has_variants = serializers.BooleanField(source='variants.exists', read_only=True)
    total_sales = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)
    is_draft = serializers.BooleanField(read_only=True)
    status = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'title', 'slug', 'price', 'category',
            'category_name', 'image_url', 'student', 'student_name',
            'seller_user_id', 'average_rating', 'is_wishlisted', 'available_stock',
            'condition', 'created_at', 'total_sales', 'has_variants',
            'is_active', 'is_draft', 'status',
        ]

    def get_status(self, obj):
        return product_status(obj)

    def get_total_sales(self, obj):
        """Paid units sold, from the ``with_stats`` annotation."""
        return getattr(obj, '_total_sales', None) or 0

    def get_is_wishlisted(self, obj):
        """
        Return True if the product is in the current user's wishlist, False otherwise.

        This method requires the request object to be passed in the serializer context.
        """
        annotated = getattr(obj, '_is_wishlisted', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            try:
                return request.user.wishlist.products.filter(id=obj.id).exists()
            except request.user.wishlist.RelatedObjectDoesNotExist:
                return False
        return False

    def get_image_url(self, obj):
        """
        Return the absolute URL of the product image, if any.

        This method requires the request object to be passed in the serializer context.
        """
        if obj.image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.image.url)
        return None


class ProductDetailSerializer(serializers.ModelSerializer):
    category = CategorySerializer()
    student = serializers.SerializerMethodField()
    seller_user_id = serializers.UUIDField(source='student.user_id', read_only=True)
    reviews = serializers.SerializerMethodField()
    is_wishlisted = serializers.SerializerMethodField()
    available_stock = serializers.IntegerField(read_only=True)
    image_url = serializers.SerializerMethodField()
    related_products = serializers.SerializerMethodField()
    variants = ProductVariantSerializer(many=True, read_only=True)
    statistics = serializers.SerializerMethodField()
    total_sales = serializers.SerializerMethodField()
    total_revenue = serializers.SerializerMethodField()
    last_sale_date = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)
    is_draft = serializers.BooleanField(read_only=True)
    status = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'title', 'slug', 'description', 'price',
            'category', 'image_url', 'student', 'seller_user_id', 'reviews',
            'is_wishlisted', 'available_stock', 'condition',
            'created_at', 'updated_at', 'related_products',
            'views_count', 'variants', 'statistics',
            'total_sales', 'total_revenue', 'last_sale_date',
            'is_active', 'is_draft', 'status'
        ]

    def get_status(self, obj):
        return product_status(obj)

    def get_total_sales(self, obj):
        return paid_sale_stats(obj)[0]

    def get_total_revenue(self, obj):
        return paid_sale_stats(obj)[1]

    def get_last_sale_date(self, obj):
        return paid_sale_stats(obj)[2]

    def get_statistics(self, obj):
        total_sales, total_revenue, last_sale_date = paid_sale_stats(obj)
        return {
            'total_sales': total_sales,
            'total_revenue': float(total_revenue),
            'last_sale_date': last_sale_date,
            'average_rating': float(obj.average_rating),
            'review_count': obj.review_count,
            'views_count': obj.views_count
        }

    def get_student(self, obj):
        """
        Return a dictionary with the student's id, username, average rating, products count and join date.
        """
        student = obj.student
        average_rating = student.products.aggregate(Avg('reviews__rating'))['reviews__rating__avg'] or 0
        return {
            'id': student.id,
            'username': student.user.username,
            'rating': average_rating,
            'products_count': student.products.count(),
            'joined_date': student.user.date_joined
        }

    def get_reviews(self, obj):
        recent_reviews = obj.reviews.select_related('reviewer').order_by('-timestamp')[:3]
        return {
            'average': obj.average_rating,
            'count': obj.review_count,
            'recent': ReviewSerializer(recent_reviews, many=True).data
        }

    def get_is_wishlisted(self, obj):
        annotated = getattr(obj, '_is_wishlisted', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            try:
                return request.user.wishlist.products.filter(id=obj.id).exists()
            except request.user.wishlist.RelatedObjectDoesNotExist:
                return False
        return False

    def get_image_url(self, obj):
        if obj.image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.image.url)
        return None

    def get_related_products(self, obj):
        request = self.context.get('request')
        related = Product.objects.visible().filter(
            category=obj.category
        ).exclude(
            id=obj.id
        ).with_stats(
            request.user if request else None
        ).annotate(
            similarity_score=Count('reviews')
        ).order_by('-created_at')[:4]
        return ProductListSerializer(
            related,
            many=True,
            context=self.context
        ).data


class ProductCreateSerializer(serializers.ModelSerializer):
    variants = ProductVariantSerializer(many=True, required=False)
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ]
    )

    class Meta:
        model = Product
        fields = [
            'title', 'description', 'price', 'category',
            'image', 'condition', 'stock', 'variants'
        ]

    def validate_price(self, value):
        """Validate price is reasonable"""
        if not isinstance(value, Decimal):
            value = Decimal(str(value))
        min_value = Decimal('0.01')
        max_value = Decimal('999999.99')
        if value < min_value:
            raise serializers.ValidationError(f"Price must be at least {min_value}")
        if value > max_value:
            raise serializers.ValidationError(f"Price cannot exceed {max_value}")
        return value

    def validate_stock(self, value):
        """Validate stock quantity"""
        if value < 0:
            raise serializers.ValidationError("Stock cannot be negative")
        if value > 10000:  # Reasonable maximum
            raise serializers.ValidationError("Stock quantity is unreasonably high")
        return value

    def create(self, validated_data):
        variants_data = validated_data.pop('variants', [])
        product = Product.objects.create(**validated_data)

        for variant_data in variants_data:
            variant = ProductVariant.objects.create(**variant_data)
            product.variants.add(variant)

        return product


class ProductUpdateSerializer(serializers.ModelSerializer):
    variants = ProductVariantSerializer(many=True, required=False)
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ]
    )

    class Meta:
        model = Product
        fields = [
            'title', 'description', 'price', 'category',
            'image', 'condition', 'stock', 'is_active',
            'variants'
        ]

    def update(self, instance, validated_data):
        variants_data = validated_data.pop('variants', None)
        stock = validated_data.pop('stock', None)

        # Stock goes through update_stock(), which re-checks reserved_stock
        # in the database instead of trusting this possibly stale instance.
        if stock is not None:
            try:
                instance.update_stock(stock)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    {'stock': exc.messages}
                ) from exc

        update_fields = list(validated_data)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if update_fields:
            instance.save(update_fields=update_fields)

        if variants_data is not None:
            # Remove existing variants
            instance.variants.clear()
            # Add new variants
            for variant_data in variants_data:
                variant = ProductVariant.objects.create(**variant_data)
                instance.variants.add(variant)

        return instance

    def validate(self, attrs):
        instance = getattr(self, 'instance', None)
        if instance and instance.student.user != self.context['request'].user:
            raise serializers.ValidationError(
                "You don't have permission to update this product"
            )

        # Validate stock changes
        if 'stock' in attrs:
            new_stock = attrs['stock']
            if instance and new_stock < instance.reserved_stock:
                raise serializers.ValidationError(
                    "New stock level cannot be less than reserved stock"
                )

        return attrs


class ProductSearchSerializer(serializers.Serializer):
    query = serializers.CharField(required=False, allow_blank=True)
    # Category PKs are 32-bit signed integers (Django AutoField); an unbounded
    # value overflows the column in the ORM and raises an unhandled error.
    category = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=2**31 - 1,
    )
    min_price = serializers.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ]
    )
    max_price = serializers.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ]
    )
    condition = serializers.ChoiceField(
        required=False,
        choices=Product.CONDITION_CHOICES
    )
    sort_by = serializers.ChoiceField(
        required=False,
        choices=[
            'price_asc',
            'price_desc',
            'newest',
            'rating',
            'popularity'
        ]
    )
    in_stock = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if (min_price := attrs.get('min_price')) and (max_price := attrs.get('max_price')):
            if min_price > max_price:
                raise serializers.ValidationError(
                    "Minimum price cannot be greater than maximum price"
                )
        return attrs


class ProductBulkActionSerializer(serializers.Serializer):
    product_ids = serializers.ListField(
        child=serializers.IntegerField(),
        min_length=1,
        max_length=100  # Reasonable limit
    )
    action = serializers.ChoiceField(
        choices=['delete', 'activate', 'deactivate']
    )

    def validate_product_ids(self, value):
        """Validate product IDs exist and belong to user"""
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError("Authentication required")

        existing_ids = set(Product.objects.filter(
            id__in=value,
            student__user=request.user
        ).values_list('id', flat=True))

        invalid_ids = set(value) - existing_ids
        if invalid_ids:
            raise serializers.ValidationError(
                f"Invalid product IDs: {', '.join(map(str, invalid_ids))}"
            )

        return value


class ProductDraftSerializer(serializers.ModelSerializer):
    """Serializer for product drafts"""
    variants = ProductVariantSerializer(many=True, required=False)
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ],
        required=False
    )

    class Meta:
        model = Product
        fields = [
            'id', 'title', 'description', 'price', 'category',
            'image', 'condition', 'stock', 'variants', 'is_draft',
            'created_at', 'updated_at', 'slug',
            # Textbook metadata: the product form collects these and they must
            # not be silently dropped on save.
            'isbn', 'author', 'edition', 'course_code', 'subject',
            'exchange_option',
        ]
        read_only_fields = ['slug', 'created_at', 'updated_at']

    def validate(self, attrs):
        """Validate draft data - less strict than published products"""
        # For drafts, we allow partial data
        return attrs

    def create(self, validated_data):
        variants_data = validated_data.pop('variants', [])
        validated_data['is_draft'] = True
        student = require_student_profile(self.context['request'].user)
        product = Product.objects.create(student=student, **validated_data)

        # Create variants if provided
        for variant_data in variants_data:
            variant = ProductVariant.objects.create(**variant_data)
            product.variants.add(variant)

        return product

    def update(self, instance, validated_data):
        variants_data = validated_data.pop('variants', None)
        product = super().update(instance, validated_data)

        if variants_data is not None:
            # Remove existing variants
            product.variants.clear()
            # Add new variants
            for variant_data in variants_data:
                variant = ProductVariant.objects.create(**variant_data)
                product.variants.add(variant)

        return product


class ProductValidationSerializer(serializers.Serializer):
    """Serializer for validating product data before saving"""
    title = serializers.CharField(max_length=100, required=False)
    description = serializers.CharField(required=False)
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('999999.99'))
        ],
        required=False
    )
    category = serializers.IntegerField(required=False)
    condition = serializers.ChoiceField(
        choices=Product.CONDITION_CHOICES,
        required=False
    )
    stock = serializers.IntegerField(min_value=0, required=False)

    def validate_category(self, value):
        """Validate category exists"""
        if value and not Category.objects.filter(id=value).exists():
            raise serializers.ValidationError("Invalid category")
        return value

    def validate(self, attrs):
        """Validate the product data and return validation results"""
        errors = {}
        warnings = []

        # Check required fields for publishing
        if not attrs.get('title'):
            errors['title'] = 'Title is required'
        elif len(attrs['title']) < 3:
            warnings.append('Title should be at least 3 characters long')

        if not attrs.get('description'):
            errors['description'] = 'Description is required'
        elif len(attrs['description']) < 10:
            warnings.append('Description should be at least 10 characters long')

        if not attrs.get('price'):
            errors['price'] = 'Price is required'

        if not attrs.get('category'):
            errors['category'] = 'Category is required'

        # Additional validations
        if attrs.get('price') and attrs['price'] < Decimal('1.00'):
            warnings.append('Very low price - consider if this is correct')

        return {
            'is_valid': len(errors) == 0,
            'errors': errors,
            'warnings': warnings,
            'data': attrs
        }


MAX_PRODUCT_IMAGE_PIXELS = 25_000_000  # decompression-bomb guard before full decode


class ImageUploadSerializer(serializers.Serializer):
    """Serializer for image upload"""
    image = serializers.ImageField()

    def validate_image(self, value):
        """Validate image file"""
        # Check file size (max 5MB)
        if value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError("Image file too large. Maximum size is 5MB.")

        # Check file type
        allowed_types = ['image/jpeg', 'image/png', 'image/webp']
        if value.content_type not in allowed_types:
            raise serializers.ValidationError("Invalid image format. Only JPEG, PNG, and WebP are allowed.")

        # The byte-size check above says nothing about the decoded size: a
        # small file can expand to a huge bitmap. Reject it from the header
        # dimensions before anything decodes or stores it.
        value.seek(0)
        try:
            from PIL import Image

            with Image.open(value) as image:
                if image.width * image.height > MAX_PRODUCT_IMAGE_PIXELS:
                    raise serializers.ValidationError(
                        "Image dimensions are too large. Maximum is 25 megapixels."
                    )
        finally:
            value.seek(0)

        return value


class ProductSerializer(serializers.ModelSerializer):
    # CustomUser id of the seller, for viewer-side gates (own listing).
    seller_user_id = serializers.UUIDField(source='student.user_id', read_only=True)

    class Meta:
        model = Product
        fields = [
            'id', 'title', 'description', 'price', 'category',
            'image', 'student', 'seller_user_id', 'created_at', 'updated_at', 'slug',
            'condition', 'stock', 'isbn', 'author', 'edition',
            'course_code', 'subject', 'exchange_option'
        ]
