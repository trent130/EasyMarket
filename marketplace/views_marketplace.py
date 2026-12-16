import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.db.models import Avg, Count, F, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from products.models import Category, Product
from products.serializers import ProductSerializer
from users.pagination import CamelCasePagination
from users.permissions import TwoFactorVerified

from .models import Cart, CartItem, Review, WishList
from .serializers_marketplace import (
    CartItemSerializer,
    CartSerializer,
    ReviewSerializer,
    SearchResultSerializer,
    WishListSerializer,
)

logger = logging.getLogger(__name__)


def _available_stock(product):
    """Stock a buyer can still take: total minus reservations.

    Mirrors what listings expose as ``available_stock`` so the cart guards
    and the UI gate on the same number.
    """
    return max(0, product.stock - product.reserved_stock)


def _own_listing_response():
    """A seller can never buy their own listing."""
    return Response(
        {
            'error': 'You cannot buy your own listing.',
            'code': 'own_listing',
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _insufficient_stock_response(product, current_quantity, requested_quantity):
    available = _available_stock(product)
    return Response(
        {
            'error': (
                f'Not enough stock. Available: {available}, '
                f'Current in cart: {current_quantity}, '
                f'Requested: {requested_quantity}'
            ),
            'code': 'insufficient_stock',
            'available_stock': available,
            'current_quantity': current_quantity,
            'requested_quantity': requested_quantity,
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


class CartViewSet(viewsets.ModelViewSet):
    serializer_class = CartSerializer
    permission_classes = [permissions.IsAuthenticated, TwoFactorVerified]

    def get_queryset(self):
        return (
            Cart.objects
            .filter(user=self.request.user)
            .prefetch_related(
                Prefetch(
                    'cartitem_set',
                    queryset=CartItem.objects.select_related('product__student__user'),
                )
            )
        )

    def list(self, request):
        """Return the user's cart, creating it if it doesn't exist."""
        try:
            cart = (
                Cart.objects
                .prefetch_related(
                    Prefetch(
                        'cartitem_set',
                        queryset=CartItem.objects.select_related('product__student__user'),
                    )
                )
                .get(user=request.user)
            )
        except Cart.DoesNotExist:
            cart = Cart.objects.create(user=request.user)
        serializer = self.get_serializer(cart)
        return Response(serializer.data)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=['post'])
    def add_item(self, request, pk=None):
        """Add item to cart - updates quantity if item already exists"""
        cart = self.get_object()
        product_id = request.data.get('product')
        quantity = request.data.get('quantity', 1)

        if not product_id:
            return Response(
                {'error': 'product is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # Validate quantity
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid quantity value'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if quantity <= 0:
                return Response(
                    {'error': 'quantity must be greater than 0'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Get the product
            try:
                product = Product.objects.visible().get(id=product_id)
            except Product.DoesNotExist:
                return Response(
                    {'error': 'Product not found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid product_id'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if product.student.user_id == request.user.id:
                return _own_listing_response()

            # Check if item already exists in cart
            existing_item = cart.cartitem_set.filter(product=product).first()

            if existing_item:
                # Update existing item quantity
                new_quantity = existing_item.quantity + quantity

                # Check stock availability
                if new_quantity > _available_stock(product):
                    return _insufficient_stock_response(
                        product, existing_item.quantity, quantity
                    )

                existing_item.quantity = new_quantity
                existing_item.save()
                serializer = CartItemSerializer(existing_item)

                return Response({
                    'message': 'Item quantity updated successfully',
                    'item': serializer.data,
                    'action': 'updated'
                })
            else:
                # Create new cart item
                # Check stock availability
                if quantity > _available_stock(product):
                    return _insufficient_stock_response(product, 0, quantity)

                cart_item = CartItem.objects.create(
                    cart=cart,
                    product=product,
                    quantity=quantity
                )
                serializer = CartItemSerializer(cart_item)

                return Response({
                    'message': 'Item added to cart successfully',
                    'item': serializer.data,
                    'action': 'created'
                })

        except ValueError:
            return Response(
                {'error': 'Invalid quantity value'},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            logger.error(f"Error adding item to cart: {str(e)}")
            return Response(
                {'error': 'An error occurred while adding item to cart'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=True, methods=['post'])
    def remove_item(self, request, pk=None):
        cart = self.get_object()
        item_id = request.data.get('item_id')
        try:
            item = cart.cartitem_set.get(id=item_id)
            item.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except CartItem.DoesNotExist:
            return Response(
                {'error': 'Item not found'},
                status=status.HTTP_404_NOT_FOUND
            )

    @action(detail=True, methods=['post'])
    def clear(self, request, pk=None):
        cart = self.get_object()
        cart.cartitem_set.all().delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'])
    def add(self, request):
        """Add item to user's cart - updates quantity if item already exists"""
        try:
            product_id = request.data.get('product_id')
            quantity = request.data.get('quantity', 1)

            if not product_id:
                return Response(
                    {'error': 'product_id is required'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Validate quantity
            try:
                quantity = int(quantity)
                if quantity <= 0:
                    return Response(
                        {'error': 'quantity must be greater than 0'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid quantity value'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            with db_transaction.atomic():
                # Get or create user's cart
                cart, created = Cart.objects.get_or_create(user=request.user)

                # Lock the product so concurrent adds for it serialise: the
                # get-or-create below is then race-free, and the unique
                # constraint on (cart, product) is the final backstop.
                try:
                    product = Product.objects.select_for_update().visible().get(
                        id=product_id
                    )
                except Product.DoesNotExist:
                    return Response(
                        {'error': 'Product not found'},
                        status=status.HTTP_404_NOT_FOUND
                    )
                except (TypeError, ValueError):
                    # id is not an integer (e.g. "1 OR 1=1" or [1]);
                    # the ORM raises before it ever reaches the database.
                    return Response(
                        {'error': 'Invalid product_id'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if product.student.user_id == request.user.id:
                    return _own_listing_response()

                existing_item = (
                    CartItem.objects.select_for_update()
                    .filter(cart=cart, product=product)
                    .first()
                )

                if existing_item:
                    previous_quantity = existing_item.quantity
                    new_quantity = previous_quantity + quantity

                    # Check stock availability
                    if new_quantity > _available_stock(product):
                        return _insufficient_stock_response(
                            product, previous_quantity, quantity
                        )

                    # Atomic increment: no read-modify-write on the quantity.
                    CartItem.objects.filter(pk=existing_item.pk).update(
                        quantity=F('quantity') + quantity
                    )
                    existing_item.refresh_from_db()
                    serializer = CartItemSerializer(existing_item)

                    logger.info(f"Updated cart item quantity for user {request.user.username}: Product {product.id}, New quantity: {new_quantity}")

                    return Response({
                        'message': 'Item quantity updated successfully',
                        'item': serializer.data,
                        'action': 'updated',
                        'previous_quantity': previous_quantity,
                        'new_quantity': existing_item.quantity
                    })

                # Create new cart item
                # Check stock availability
                if quantity > _available_stock(product):
                    return _insufficient_stock_response(product, 0, quantity)

                cart_item = CartItem.objects.create(
                    cart=cart,
                    product=product,
                    quantity=quantity
                )
                serializer = CartItemSerializer(cart_item)

                logger.info(f"Added new item to cart for user {request.user.username}: Product {product.id}, Quantity: {quantity}")

                return Response({
                    'message': 'Item added to cart successfully',
                    'item': serializer.data,
                    'action': 'created',
                    'quantity': quantity
                }, status=status.HTTP_201_CREATED)

        except Exception as e:
            logger.error(f"Error adding item to cart: {str(e)}")
            return Response(
                {'error': 'An error occurred while adding item to cart'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['post'], url_path='update-quantity')
    def update_quantity(self, request):
        """Update the quantity of an item in the cart"""
        try:
            product_id = request.data.get('product_id')
            new_quantity = request.data.get('quantity')

            if not product_id:
                return Response(
                    {'error': 'product_id is required'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if new_quantity is None:
                return Response(
                    {'error': 'quantity is required'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Validate quantity
            try:
                new_quantity = int(new_quantity)
                if new_quantity < 0:
                    return Response(
                        {'error': 'quantity cannot be negative'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid quantity value'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            with db_transaction.atomic():
                # Get user's cart
                try:
                    cart = Cart.objects.get(user=request.user)
                except Cart.DoesNotExist:
                    return Response(
                        {'error': 'Cart not found'},
                        status=status.HTTP_404_NOT_FOUND
                    )

                # Lock product then cart line: the locked rows make the
                # stock check and the quantity write one consistent step.
                try:
                    product = Product.objects.select_for_update().visible().get(
                        id=product_id
                    )
                except Product.DoesNotExist:
                    return Response(
                        {'error': 'Product not found'},
                        status=status.HTTP_404_NOT_FOUND
                    )
                except (TypeError, ValueError):
                    return Response(
                        {'error': 'Invalid product_id'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if product.student.user_id == request.user.id:
                    return _own_listing_response()

                try:
                    cart_item = CartItem.objects.select_for_update().get(
                        cart=cart, product=product
                    )
                except CartItem.DoesNotExist:
                    return Response(
                        {'error': 'Item not found in cart'},
                        status=status.HTTP_404_NOT_FOUND
                    )

                # If quantity is 0, remove the item
                if new_quantity == 0:
                    cart_item.delete()
                    return Response({
                        'message': 'Item removed from cart',
                        'action': 'removed',
                        'product_id': product_id
                    })

                # Check stock availability
                if new_quantity > _available_stock(product):
                    return _insufficient_stock_response(
                        product, cart_item.quantity, new_quantity
                    )

                # Update quantity atomically from the locked value.
                old_quantity = cart_item.quantity
                CartItem.objects.filter(pk=cart_item.pk).update(
                    quantity=F('quantity') + (new_quantity - old_quantity)
                )
                cart_item.refresh_from_db()

                serializer = CartItemSerializer(cart_item)

                logger.info(f"Updated cart item quantity for user {request.user.username}: Product {product.id}, Old: {old_quantity}, New: {new_quantity}")

                return Response({
                    'message': 'Item quantity updated successfully',
                    'item': serializer.data,
                    'action': 'updated',
                    'previous_quantity': old_quantity,
                    'new_quantity': cart_item.quantity
                })

        except Exception as e:
            logger.error(f"Error updating cart item quantity: {str(e)}")
            return Response(
                {'error': 'An error occurred while updating item quantity'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class WishListViewSet(viewsets.ModelViewSet):
    serializer_class = WishListSerializer
    permission_classes = [IsAuthenticated, TwoFactorVerified]

    def get_queryset(self):
        logger.info(f"Fetching wishlist for user: {self.request.user}")
        return WishList.objects.filter(user=self.request.user)

    def list(self, request):
        """Get user's wishlist with products and seller information"""
        try:
            wishlist, created = WishList.objects.prefetch_related(
                Prefetch('products', queryset=Product.objects.with_stats(request.user))
            ).get_or_create(user=request.user)
            serializer = self.get_serializer(wishlist, context={'request': request})
            return Response(serializer.data)
        except Exception as e:
            logger.error(f"Error fetching wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while fetching wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'])
    def add_product(self, request):
        """Add product to user's wishlist by product ID"""
        try:
            # Get or create user's wishlist
            wishlist, created = WishList.objects.get_or_create(user=request.user)

            # Get product ID from request data
            product_id = request.data.get('product_id')
            if not product_id:
                return Response(
                    {'error': 'product_id is required'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Get product by ID
            try:
                product = Product.objects.visible().get(id=product_id)
            except Product.DoesNotExist:
                return Response(
                    {'error': 'Product not found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid product_id'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Check if product is already in wishlist
            if wishlist.products.filter(id=product.id).exists():
                return Response(
                    {'message': 'Product already in wishlist'},
                    status=status.HTTP_200_OK
                )

            # Add product to wishlist
            wishlist.products.add(product)

            logger.info(f"Product {product.id} added to wishlist for user {request.user.username}")

            return Response(
                {'message': 'Product added to wishlist successfully'},
                status=status.HTTP_201_CREATED
            )

        except Exception as e:
            logger.error(f"Error adding product to wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while adding product to wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['post'])
    def add_product_by_slug(self, request, product_slug=None):
        """Add product to user's wishlist by product slug"""
        try:
            # Get or create user's wishlist
            wishlist, created = WishList.objects.get_or_create(user=request.user)

            # Get product by slug
            product = get_object_or_404(Product.objects.visible(), slug=product_slug)

            # Check if product is already in wishlist
            if wishlist.products.filter(id=product.id).exists():
                return Response(
                    {'message': 'Product already in wishlist'},
                    status=status.HTTP_200_OK
                )

            # Add product to wishlist
            wishlist.products.add(product)

            logger.info(f"Product {product.slug} added to wishlist for user {request.user.username}")

            return Response(
                {'message': 'Product added to wishlist successfully'},
                status=status.HTTP_200_OK
            )

        except (Product.DoesNotExist, Http404):
            return Response(
                {'error': 'Product not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            logger.error(f"Error adding product to wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while adding product to wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['post'])
    def remove_product(self, request):
        """Remove product from user's wishlist by product ID"""
        try:
            # Get user's wishlist
            try:
                wishlist = WishList.objects.get(user=request.user)
            except WishList.DoesNotExist:
                return Response(
                    {'error': 'Wishlist not found'},
                    status=status.HTTP_404_NOT_FOUND
                )

            # Get product ID from request data
            product_id = request.data.get('product_id')
            if not product_id:
                return Response(
                    {'error': 'product_id is required'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Get product by ID
            try:
                product = Product.objects.visible().get(id=product_id)
            except Product.DoesNotExist:
                return Response(
                    {'error': 'Product not found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Invalid product_id'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Remove product from wishlist
            wishlist.products.remove(product)

            logger.info(f"Product {product.id} removed from wishlist for user {request.user.username}")

            return Response(
                {'message': 'Product removed from wishlist successfully'},
                status=status.HTTP_204_NO_CONTENT
            )

        except Exception as e:
            logger.error(f"Error removing product from wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while removing product from wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['post'])
    def remove_product_by_slug(self, request, product_slug=None):
        """Remove product from user's wishlist by product slug"""
        try:
            # Get user's wishlist
            wishlist = WishList.objects.get(user=request.user)

            # Get product by slug
            product = get_object_or_404(Product.objects.visible(), slug=product_slug)

            # Remove product from wishlist
            wishlist.products.remove(product)

            logger.info(f"Product {product.slug} removed from wishlist for user {request.user.username}")

            return Response(
                {'message': 'Product removed from wishlist successfully'},
                status=status.HTTP_204_NO_CONTENT
            )

        except WishList.DoesNotExist:
            return Response(
                {'error': 'Wishlist not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except (Product.DoesNotExist, Http404):
            return Response(
                {'error': 'Product not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            logger.error(f"Error removing product from wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while removing product from wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['get'])
    def check_product(self, request, product_slug=None):
        """Check if a product is in user's wishlist"""
        try:
            # Get user's wishlist
            wishlist = WishList.objects.get(user=request.user)

            # Get product by slug
            product = get_object_or_404(Product.objects.visible(), slug=product_slug)

            # Check if product is in wishlist
            is_in_wishlist = wishlist.products.filter(id=product.id).exists()

            return Response({
                'in_wishlist': is_in_wishlist,
                'product_slug': product_slug
            })

        except WishList.DoesNotExist:
            return Response({
                'in_wishlist': False,
                'product_slug': product_slug
            })
        except (Product.DoesNotExist, Http404):
            return Response(
                {'error': 'Product not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            logger.error(f"Error checking product in wishlist: {str(e)}")
            return Response(
                {'error': 'An error occurred while checking wishlist'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['get'])
    def by_seller(self, request):
        """Get wishlist items grouped by seller"""
        try:
            wishlist, created = WishList.objects.get_or_create(user=request.user)

            # Group products by seller
            sellers_data = {}
            for product in wishlist.products.select_related('student__user').all():
                seller_id = product.student.id
                seller_username = product.student.user.username

                if seller_id not in sellers_data:
                    # Public seller identity only - no email or account dates.
                    sellers_data[seller_id] = {
                        'seller': {
                            'id': seller_id,
                            'username': seller_username,
                        },
                        'products': []
                    }

                # Add product data
                product_data = {
                    'id': product.id,
                    'title': product.title,
                    'slug': product.slug,
                    'price': product.price,
                    'condition': product.condition,
                    'image_url': request.build_absolute_uri(product.image.url) if product.image else None,
                    'category_name': product.category.name,
                    'created_at': product.created_at,
                    'available_stock': product.stock - product.reserved_stock,
                }

                sellers_data[seller_id]['products'].append(product_data)

            # Convert to list format
            result = {
                'sellers': list(sellers_data.values()),
                'total_sellers': len(sellers_data),
                'total_products': wishlist.products.count()
            }

            return Response(result)

        except Exception as e:
            logger.error(f"Error fetching wishlist by seller: {str(e)}")
            return Response(
                {'error': 'An error occurred while fetching wishlist by seller'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class IsReviewAuthorOrReadOnly(permissions.BasePermission):
    """Only the review's author may modify or delete it."""

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.reviewer_id == request.user.id


class ReviewViewSet(viewsets.ModelViewSet):
    serializer_class = ReviewSerializer
    permission_classes = [IsAuthenticated, TwoFactorVerified, IsReviewAuthorOrReadOnly]
    pagination_class = CamelCasePagination

    @staticmethod
    def _int_param(params, name):
        value = params.get(name)
        if value in (None, ''):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValidationError({name: 'Must be an integer.'})

    @staticmethod
    def _uuid_param(params, name):
        value = params.get(name)
        if value in (None, ''):
            return None
        try:
            return uuid.UUID(str(value))
        except (TypeError, ValueError):
            raise ValidationError({name: 'Must be a UUID.'})

    def get_permissions(self):
        # The per-product review feed is public; everything else, and every
        # mutation, stays behind authentication.
        if self.action == 'list' and (
            self.kwargs.get('product_id') is not None
            or self.request.query_params.get('productId')
        ):
            return [permissions.AllowAny()]
        return [permission() for permission in self.permission_classes]

    def get_queryset(self):
        params = self.request.query_params
        product_id = self.kwargs.get('product_id')
        if product_id is None:
            product_id = self._int_param(params, 'productId')
        else:
            product_id = int(product_id)

        if self.action == 'list' and product_id is not None:
            queryset = Review.objects.filter(
                product_id=product_id,
                product__is_active=True,
                product__is_draft=False,
            ).select_related('reviewer')
        else:
            queryset = Review.objects.filter(
                Q(reviewer=self.request.user) |
                Q(product__student__user=self.request.user)
            )

        if self.action != 'list':
            return queryset

        user_id = self._uuid_param(params, 'userId')
        if user_id is not None:
            queryset = queryset.filter(reviewer_id=user_id)

        min_rating = self._int_param(params, 'minRating')
        if min_rating is not None:
            queryset = queryset.filter(rating__gte=min_rating)

        max_rating = self._int_param(params, 'maxRating')
        if max_rating is not None:
            queryset = queryset.filter(rating__lte=max_rating)

        return queryset.order_by('-timestamp')

    @staticmethod
    def _save_with_integrity_guard(serializer, **save_kwargs):
        """Turn a duplicate-review UNIQUE race into a 400 instead of a 500.

        The serializer's exists() check can pass and then lose the race to a
        concurrent insert, so the database constraint is the real backstop.
        After the savepoint rolls back, only report a duplicate when one
        actually exists for (product, reviewer); any other integrity failure
        is logged and re-raised unchanged.
        """
        try:
            with db_transaction.atomic():
                serializer.save(**save_kwargs)
        except IntegrityError:
            instance = serializer.instance
            product = serializer.validated_data.get('product')
            reviewer = save_kwargs.get('reviewer')
            if instance is not None:
                product = product or instance.product
                reviewer = reviewer or instance.reviewer
            if product is not None and reviewer is not None:
                duplicates = Review.objects.filter(
                    product=product, reviewer=reviewer
                )
                if instance is not None:
                    duplicates = duplicates.exclude(pk=instance.pk)
                if duplicates.exists():
                    raise ValidationError(
                        {'error': 'You have already reviewed this product.'}
                    )
            logger.exception('Review save failed with an integrity error')
            raise

    def perform_create(self, serializer):
        self._save_with_integrity_guard(serializer, reviewer=self.request.user)

    def perform_update(self, serializer):
        self._save_with_integrity_guard(serializer)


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

