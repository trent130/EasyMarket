from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from rest_framework import serializers

# from django.core.exceptions import ValidationError
# from django.utils.text import slugify
from ..models import Category, Product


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
