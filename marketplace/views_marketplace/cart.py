import logging

from django.db import transaction as db_transaction
from django.db.models import F, Prefetch
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from products.models import Product
from users.permissions import TwoFactorVerified

from ..models import Cart, CartItem
from ..serializers_marketplace import (
    CartItemSerializer,
    CartSerializer,
)
from .common import (
    _available_stock,
    _insufficient_stock_response,
    _own_listing_response,
)

logger = logging.getLogger(__name__)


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

