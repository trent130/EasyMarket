from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from rest_framework import serializers

from users.utils.profiles import require_student_profile

# from django.core.exceptions import ValidationError
# from django.utils.text import slugify
from ..models import Product, ProductVariant
from .catalog import ProductVariantSerializer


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
