from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction as db_transaction
from rest_framework import serializers

from marketplace.models import CartItem
from products.models import Product

from .models import Order, OrderItem, Refund, ShippingAddress

User = get_user_model()


class OrderUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name']


class ShippingAddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShippingAddress
        fields = [
            'id', 'first_name', 'last_name', 'email', 'phone',
            'address', 'city', 'postal_code', 'is_default',
        ]
        read_only_fields = ['id']


class OrderItemSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(write_only=True)
    quantity = serializers.IntegerField(min_value=1)
    product_name = serializers.CharField(source='product.title', read_only=True)
    product_image = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ['id', 'product_id', 'product_name', 'product_image', 'quantity', 'price', 'total']
        read_only_fields = ['id', 'price', 'total']

    def get_product_image(self, obj):
        if obj.product and hasattr(obj.product, 'images'):
            first = obj.product.images.first()
            if first:
                return first.image.url
        return None

    def get_total(self, obj):
        return str(Decimal(str(obj.price)) * obj.quantity)

    def validate_product_id(self, value):
        if not Product.objects.filter(
            id=value, is_active=True, is_draft=False
        ).exists():
            raise serializers.ValidationError('Product not found or unavailable.')
        return value


class OrderCreateSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True)
    shipping_address = ShippingAddressSerializer(required=False)

    class Meta:
        model = Order
        fields = ['items', 'shipping_address', 'payment_method', 'notes']

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one item is required.')
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            # Defense in depth: the cart is client-manipulable, so the order
            # itself must refuse a seller buying their own listing.
            product_ids = [item['product_id'] for item in value]
            if Product.objects.filter(
                id__in=product_ids, student__user=user
            ).exists():
                raise serializers.ValidationError(
                    'You cannot buy your own listing.'
                )
        return value

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        shipping_data = validated_data.pop('shipping_address', None)

        # If any line fails (unavailable product, missing stock) the whole
        # order, its items and its stock reservations are rolled back.
        with db_transaction.atomic():
            shipping_address = None
            if shipping_data:
                shipping_address = ShippingAddress.objects.create(
                    user=validated_data['user'],
                    **shipping_data,
                )

            order = Order.objects.create(
                **validated_data,
                shipping_address=shipping_address,
                total_amount=Decimal('0.00'),
            )

            # Lock every product once, in a deterministic order, so two
            # concurrent orders with overlapping items cannot deadlock.
            product_ids = sorted({item['product_id'] for item in items_data})
            locked_products = {
                product.id: product
                for product in Product.objects.select_for_update()
                .filter(id__in=product_ids)
                .order_by('id')
            }

            total = Decimal('0.00')
            for item_data in items_data:
                product = locked_products.get(item_data['product_id'])
                if product is None:
                    raise serializers.ValidationError({
                        'items': 'Product not found.'
                    })
                if not product.is_active or product.is_draft:
                    raise serializers.ValidationError({
                        'items': f'Product {product.id} is not available.'
                    })
                qty = item_data['quantity']
                try:
                    reserved = product.reserve_stock(qty)
                except DjangoValidationError as exc:
                    raise serializers.ValidationError({
                        'items': str(exc)
                    }) from exc
                if not reserved:
                    raise serializers.ValidationError({
                        'items': f'Not enough stock for product {product.id}.'
                    })
                price = product.price
                total += Decimal(str(price)) * qty
                OrderItem.objects.create(
                    order=order, product=product, quantity=qty, price=price
                )

            order.total_amount = total
            order.stock_reserved = True
            order.save(update_fields=['total_amount', 'stock_reserved'])

            # The cart lines became order items. Clear them in the same
            # transaction so a failure above leaves the cart untouched.
            CartItem.objects.filter(cart__user=order.user).delete()
        return order


class OrderDetailSerializer(serializers.ModelSerializer):
    user = OrderUserSerializer(read_only=True)
    items = OrderItemSerializer(many=True, read_only=True)
    shipping_address = ShippingAddressSerializer(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    is_paid = serializers.BooleanField(read_only=True)
    can_request_refund = serializers.BooleanField(read_only=True)

    class Meta:
        model = Order
        fields = [
            'id', 'reference', 'user', 'items', 'total_amount', 'status',
            'status_display', 'cancellation_reason', 'payment_method',
            'payment_status', 'payment_date', 'is_paid', 'can_request_refund',
            'shipping_address', 'notes', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'reference', 'user', 'total_amount', 'payment_status',
            'payment_date', 'created_at', 'updated_at',
        ]


class OrderUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ['notes']


class OrderAdminUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ['status', 'payment_status', 'payment_date', 'notes']
        # Money state is written by the payment flows only, never by hand.
        read_only_fields = ['payment_status', 'payment_date']


class OrderCancellationSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True, min_length=5)

    def validate(self, data):
        order = self.context['order']
        if order.status not in ('pending', 'processing'):
            raise serializers.ValidationError(
                'Only pending or processing orders can be canceled.'
            )
        return data


class OrderTrackingSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = Order
        fields = ['id', 'reference', 'status', 'status_display', 'payment_status', 'created_at', 'updated_at']


class RefundSerializer(serializers.ModelSerializer):
    class Meta:
        model = Refund
        fields = ['id', 'order', 'reason', 'status', 'created_at']
        read_only_fields = ['id', 'status', 'created_at']
