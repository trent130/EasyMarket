
from django.db.models import Avg, Count
from rest_framework import serializers

from marketplace.models import Review

# from django.core.exceptions import ValidationError
# from django.utils.text import slugify
from ..models import Category, Product, ProductVariant
from .common import paid_sale_stats, product_status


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
