from decimal import Decimal, InvalidOperation

from django.db.models import Avg, Count, Q
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework.views import APIView

from products.models import Category, Product
from products.serializers import ProductSerializer

from ..serializers_marketplace import (
    SearchResultSerializer,
)


class SearchView(APIView):
    def get(self, request):
        query = request.query_params.get('q', '')
        category = request.query_params.get('category')
        min_price = request.query_params.get('min_price')
        max_price = request.query_params.get('max_price')
        sort_by = request.query_params.get('sort_by', 'relevance')

        # Only publicly visible listings are searchable
        products = Product.objects.visible().select_related('student__user')

        # Apply filters
        if query:
            products = products.filter(
                Q(title__icontains=query) |
                Q(description__icontains=query)
            )

        if category:
            try:
                category_id = int(category)
            except (TypeError, ValueError):
                return Response(
                    {'error': 'category must be an integer id'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            # Category PKs are 32-bit signed integers (Django AutoField);
            # larger values overflow the column in the ORM.
            if not 1 <= category_id <= 2**31 - 1:
                return Response(
                    {'error': 'category must be a valid category id'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            products = products.filter(category_id=category_id)

        if min_price:
            try:
                min_price_value = Decimal(min_price)
            except (InvalidOperation, TypeError, ValueError):
                return Response(
                    {'error': 'min_price must be a number'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not min_price_value.is_finite():
                return Response(
                    {'error': 'min_price must be a finite number'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            products = products.filter(price__gte=min_price_value)

        if max_price:
            try:
                max_price_value = Decimal(max_price)
            except (InvalidOperation, TypeError, ValueError):
                return Response(
                    {'error': 'max_price must be a number'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not max_price_value.is_finite():
                return Response(
                    {'error': 'max_price must be a finite number'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            products = products.filter(price__lte=max_price_value)

        # Apply sorting
        if sort_by == 'price_asc':
            products = products.order_by('price')
        elif sort_by == 'price_desc':
            products = products.order_by('-price')
        elif sort_by == 'newest':
            products = products.order_by('-created_at')

        # Get category aggregations
        category_ids = products.values_list('category', flat=True).distinct()
        categories = Category.objects.filter(
            id__in=category_ids
        ).annotate(
            product_count=Count('products', filter=Q(products__id__in=products.values_list('id', flat=True)))
        )

        # Get price range
        price_range = {
            'min': products.order_by('price').first().price if products else 0,
            'max': products.order_by('-price').first().price if products else 0
        }

        serializer = SearchResultSerializer({
            'products': products,
            'total_results': products.count(),
            'categories': categories,
            'price_range': price_range
        })

        return Response(serializer.data)


@api_view(['GET'])
def get_recommendations(request):
    """Get product recommendations based on user's history"""
    if not request.user.is_authenticated:
        return Response(
            {'error': 'Authentication required'},
            status=status.HTTP_401_UNAUTHORIZED
        )

    # Get user's purchase history and preferences
    user_categories = set(
        Product.objects.filter(
            cartitem__cart__user=request.user
        ).values_list('category', flat=True)
    )

    # Get recommended products
    recommended = Product.objects.visible().select_related('student__user').filter(
        category__in=user_categories
    ).exclude(
        cartitem__cart__user=request.user
    ).annotate(
        avg_rating=Avg('reviews__rating')
    ).order_by('-avg_rating')[:10]

    serializer = ProductSerializer(recommended, many=True)
    return Response(serializer.data)
