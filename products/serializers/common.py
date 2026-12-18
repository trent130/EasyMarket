from decimal import Decimal

# from django.core.exceptions import ValidationError
# from django.utils.text import slugify
from ..models import paid_sale_aggregates


def paid_sale_stats(product):
    """Return (total_sales, total_revenue, last_sale_date) for a product.

    Prefers the ``with_stats`` annotations; without them (a plain instance)
    it aggregates paid order items in a single query, memoized on the
    instance, so detail responses never fall back to the never-written
    stored columns.
    """
    if hasattr(product, '_total_sales'):
        return (
            product._total_sales or 0,
            product._total_revenue or Decimal('0.00'),
            product._last_sale_date,
        )
    cached = getattr(product, '_paid_sale_stats', None)
    if cached is not None:
        return cached

    from orders.models import OrderItem

    aggregate = OrderItem.objects.filter(
        product=product, order__payment_status=True
    ).aggregate(**paid_sale_aggregates())
    result = (
        aggregate['sales'] or 0,
        aggregate['revenue'] or Decimal('0.00'),
        aggregate['last'],
    )
    product._paid_sale_stats = result
    return result


def product_status(product):
    """
    Return the single display status for a product.

    Precedence (first match wins), so overlapping flags resolve deterministically:
      1. 'sold'     - stock == 0: nothing left to buy.
      2. 'draft'    - is_draft: never published.
      3. 'inactive' - not is_active: hidden/deactivated by the seller.
      4. 'active'   - published and available.

    Availability after reservations is exposed separately as ``available_stock``.
    """
    if product.stock == 0:
        return 'sold'
    if product.is_draft:
        return 'draft'
    if not product.is_active:
        return 'inactive'
    return 'active'
