
from rest_framework import status
from rest_framework.response import Response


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
