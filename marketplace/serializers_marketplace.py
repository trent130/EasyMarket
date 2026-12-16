from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Avg
from rest_framework import serializers

from products.models import Category, Product
from products.serializers import ProductSerializer

from .models import Cart, CartItem, Review, WishList

CustomUser = get_user_model()


class ReviewerSerializer(serializers.ModelSerializer):
    """Minimal public reviewer representation (no PII)."""
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = ['id', 'username', 'avatar']

    def get_avatar(self, obj):
        request = self.context.get('request')
        try:
            avatar = obj.userprofile.avatar
        except ObjectDoesNotExist:
            return None
        if not avatar or not request:
            return None
        try:
            return request.build_absolute_uri(avatar.url)
        except ValueError:
            return None


class ReviewSerializer(serializers.ModelSerializer):
    reviewer = ReviewerSerializer(read_only=True)
    # The model field is `timestamp`; expose `created_at` as the canonical
    # name while keeping `timestamp` for existing clients.
    created_at = serializers.DateTimeField(source='timestamp', read_only=True)

    class Meta:
        model = Review
        fields = [
            'id', 'product', 'reviewer', 'rating',
            'comment', 'timestamp', 'created_at'
        ]
        read_only_fields = ['reviewer', 'timestamp', 'created_at']

    def validate_rating(self, value):
        if not (1 <= value <= 5):
            raise serializers.ValidationError("Rating must be between 1 and 5")
        return value

    def validate(self, attrs):
        request = self.context.get('request')
        # On update `product` may be absent; the stored one still applies.
        product = attrs.get(
            'product', self.instance.product if self.instance else None
        )
        user = getattr(request, 'user', None)
        if product is None or user is None or not user.is_authenticated:
            return attrs
        # Drafts and inactive listings are not public: treat them like a
        # missing product on create, and when a review is moved to one.
        if (self.instance is None or 'product' in attrs) and not (
            product.is_active and not product.is_draft
        ):
            raise serializers.ValidationError(
                {'product': 'Product not found.'}
            )
        if product.student.user_id == user.id:
            raise serializers.ValidationError(
                {'error': 'You cannot review your own product.'}
            )
        duplicates = Review.objects.filter(product=product, reviewer=user)
        if self.instance is not None:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise serializers.ValidationError(
                {'error': 'You have already reviewed this product.'}
            )
        return attrs


class CartItemSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)
    product_id = serializers.IntegerField(write_only=True)
    total_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    class Meta:
        model = CartItem
        fields = [
            'id', 'cart', 'product', 'product_id',
            'quantity', 'total_price', 'added_at'
        ]
        read_only_fields = ['cart', 'added_at', 'total_price']

    def validate_quantity(self, value):
        """
        Validate quantity is at least 1.
        """
        if value < 1:
            raise serializers.ValidationError("Quantity must be at least 1")
        return value


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True, source='cartitem_set')
    total_items = serializers.IntegerField(read_only=True)
    total_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    class Meta:
        model = Cart
        fields = [
            'id', 'user', 'items', 'total_items',
            'total_price', 'created_at', 'updated_at'
        ]
        read_only_fields = ['user', 'created_at', 'updated_at']


class WishListItemSerializer(serializers.ModelSerializer):
    """Enhanced product serializer for wishlist items with seller information"""
    category_name = serializers.CharField(source='category.name', read_only=True)
    seller = serializers.SerializerMethodField()
    seller_user_id = serializers.UUIDField(source='student.user_id', read_only=True)
    average_rating = serializers.FloatField(read_only=True)
    available_stock = serializers.IntegerField(read_only=True)
    image_url = serializers.SerializerMethodField()
    has_variants = serializers.BooleanField(source='variants.exists', read_only=True)
    total_sales = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'title', 'slug', 'price', 'category',
            'category_name', 'image_url', 'seller', 'seller_user_id',
            'average_rating', 'available_stock',
            'condition', 'created_at', 'total_sales', 'has_variants',
        ]

    def get_seller(self, obj):
        """Return detailed seller information"""
        student = obj.student
        return {
            'id': student.id,
            'username': student.user.username,
            'first_name': student.user.first_name,
            'last_name': student.user.last_name,
            'date_joined': student.user.date_joined,
            'products_count': student.products.filter(is_active=True).count(),
            'average_rating': student.products.aggregate(
                avg_rating=Avg('reviews__rating')
            )['avg_rating'] or 0.0
        }

    def get_total_sales(self, obj):
        """Paid units sold, from the ``with_stats`` annotation."""
        return getattr(obj, '_total_sales', None) or 0

    def get_image_url(self, obj):
        """Return the absolute URL of the product image"""
        if obj.image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.image.url)
        return None


class WishListSerializer(serializers.ModelSerializer):
    products = WishListItemSerializer(many=True, read_only=True)
    product_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False
    )
    total_items = serializers.SerializerMethodField()

    class Meta:
        model = WishList
        fields = ['id', 'user', 'products', 'product_ids', 'created_at', 'total_items']
        read_only_fields = ['user', 'created_at']

    def get_total_items(self, obj):
        """Return total number of items in wishlist"""
        return obj.products.count()

    def create(self, validated_data):
        """
        Create a new wishlist and add the given product IDs to it.
        Args:
            validated_data (dict): The validated data from the serializer.
        Returns:
            WishList: The newly created wishlist.
        """
        product_ids = validated_data.pop('product_ids', [])
        wishlist = WishList.objects.create(**validated_data)
        if product_ids:
            products = Product.objects.visible().filter(id__in=product_ids)
            wishlist.products.set(products)
        return wishlist


class CategorySerializer(serializers.ModelSerializer):
    product_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Category
        fields = [
            'id', 'name', 'slug', 'description',
            'image', 'product_count', 'is_active'
        ]
        read_only_fields = ['slug']


class SearchProductSerializer(ProductSerializer):
    """Search listing with the same availability number the cart guards use."""
    available_stock = serializers.IntegerField(read_only=True)

    class Meta(ProductSerializer.Meta):
        fields = ProductSerializer.Meta.fields + ['available_stock']


class SearchResultSerializer(serializers.Serializer):
    products = SearchProductSerializer(many=True)
    total_results = serializers.IntegerField()
    categories = CategorySerializer(many=True)
    price_range = serializers.DictField(
        child=serializers.DecimalField(max_digits=10, decimal_places=2)
    )
