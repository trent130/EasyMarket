from rest_framework import serializers

from products.models import Product

from .models import CalendarEvent


class CalendarEventSerializer(serializers.ModelSerializer):
    product_id = serializers.PrimaryKeyRelatedField(
        source='product',
        queryset=Product.objects.all(),
        allow_null=True,
        required=False,
    )

    class Meta:
        model = CalendarEvent
        fields = [
            'id', 'title', 'description', 'date', 'event_type',
            'product_id', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def validate_product_id(self, product):
        request = self.context.get('request')
        if (
            product is not None
            and request is not None
            and product.student.user_id != request.user.id
        ):
            raise serializers.ValidationError(
                'Product must belong to you or be empty.'
            )
        return product
