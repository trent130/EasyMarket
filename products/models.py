import logging
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Avg, Count, DecimalField, Exists, F, IntegerField, Max, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.text import slugify

logger = logging.getLogger(__name__)


def paid_sale_aggregates():
    """Aggregate expressions for a product's paid order items.

    Shared by the ``with_stats`` annotation and the serializer fallback so
    both derive total_sales, total_revenue and last_sale_date identically
    (payment date, falling back to the order creation date).
    """
    return {
        'sales': Sum('quantity'),
        'revenue': Sum(
            F('quantity') * F('price'),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        ),
        'last': Coalesce(Max('order__payment_date'), Max('order__created_at')),
    }


def validate_image_size(value):
    """Validate image size (max 5MB)"""
    filesize = value.size
    if filesize > 5 * 1024 * 1024:  # 5MB
        raise ValidationError("Maximum file size is 5MB")


class Category(models.Model):
    name = models.CharField(max_length=50, unique=True)
    description = models.TextField(blank=True)
    image = models.ImageField(
        upload_to='category_images/',
        null=True,
        default='category/default.jpg',
        validators=[validate_image_size]
    )
    slug = models.SlugField(max_length=60, unique=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Categories"
        ordering = ['name']

    def save(self, *args, **kwargs):
        """
        Save the category instance. If the slug is not set, it
        is automatically generated from the name.
        """
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        """
        Returns a string representation of the category, which is
        the name of the category.

        Returns:
            str: The string representation of the category.
        """
        return self.name

    @property
    def active_products_count(self):
        """
        Calculate the number of active products associated with this category.

        Returns:
            int: The count of products that are marked as active.
        """
        return self.products.filter(is_active=True).count()


def default_category():
    """Get or create default category"""
    category, created = Category.objects.get_or_create(
        name='Uncategorized',
        defaults={'description': 'Default category for uncategorized products'}
    )
    return category.id


class ProductVariant(models.Model):
    """Model for product variants (e.g., different sizes, colors)"""
    name = models.CharField(max_length=100)
    sku = models.CharField(max_length=50, unique=True)
    price_adjustment = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0.00,
        help_text="Price adjustment relative to base product price"
    )
    stock = models.PositiveIntegerField(default=0)
    reserved_stock = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        """
        Returns a string representation of the product variant, which is the name of the variant followed by the sku.
        Returns:
            str: The string representation of the product variant.
        """
        return f"{self.name} - {self.sku}"

    class Meta:
        ordering = ['name']


class ProductQuerySet(models.QuerySet):
    """QuerySet for products with public-visibility helpers."""

    def visible(self):
        """Products that are publicly listed (active and not drafts)."""
        return self.filter(is_active=True, is_draft=False)

    def with_stats(self, user=None):
        """Annotate the per-product statistics the serializers expose.

        Without this every product in a list re-runs its own rating and
        wishlist queries (N+1). The annotations are prefixed with ``_`` so the
        model properties can prefer them; a same-named annotation would be
        shadowed by the property descriptor.

        Paid-sale totals come from correlated subqueries rather than a join:
        joining order items and reviews in one query would multiply the rows
        and inflate the sums.
        """
        from orders.models import OrderItem

        queryset = self.annotate(
            _average_rating=Avg('reviews__rating'),
            _review_count=Count('reviews'),
        )

        paid_items = OrderItem.objects.filter(
            product=OuterRef('pk'), order__payment_status=True
        )
        totals = paid_items.values('product').annotate(**paid_sale_aggregates())
        queryset = queryset.annotate(
            _total_sales=Coalesce(
                Subquery(totals.values('sales'), output_field=IntegerField()),
                0,
            ),
            _total_revenue=Coalesce(
                Subquery(
                    totals.values('revenue'),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                Decimal('0.00'),
            ),
            _last_sale_date=Subquery(totals.values('last')),
        )

        if user is not None and user.is_authenticated:
            from marketplace.models import WishList

            queryset = queryset.annotate(
                _is_wishlisted=Exists(
                    WishList.objects.filter(user=user, products=OuterRef('pk'))
                )
            )
        return queryset


class Product(models.Model):
    CONDITION_CHOICES = [
        ('new', 'New'),
        ('like_new', 'Like New'),
        ('good', 'Good'),
        ('fair', 'Fair'),
    ]

    EXCHANGE_CHOICES = [
        ('sell', 'Sell'),
        ('exchange', 'Exchange'),
        ('both', 'Both'),
    ]

    title = models.CharField(max_length=100)
    variants = models.ManyToManyField(
        ProductVariant,
        related_name='products',
        blank=True
    )
    description = models.TextField()
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01')), MaxValueValidator(Decimal('999999.99'))]
    )
    student = models.ForeignKey(
        'users.Student',
        on_delete=models.CASCADE,
        related_name='products'
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_DEFAULT,
        default=default_category,
        related_name='products'
    )
    condition = models.CharField(
        max_length=10,
        choices=CONDITION_CHOICES,
        default='new'
    )
    
    # Textbook-specific fields (optional)
    isbn = models.CharField(max_length=13, blank=True, null=True, db_index=True)
    author = models.CharField(max_length=200, blank=True, null=True)
    edition = models.CharField(max_length=50, blank=True, null=True)
    course_code = models.CharField(max_length=20, blank=True, null=True)
    subject = models.CharField(max_length=100, blank=True, null=True)
    exchange_option = models.CharField(
        max_length=10,
        choices=EXCHANGE_CHOICES,
        blank=True,
        null=True
    )
    
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    image = models.ImageField(
        upload_to='product_images/',
        blank=True,
        validators=[validate_image_size]
    )
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    stock = models.PositiveIntegerField(default=1)
    reserved_stock = models.PositiveIntegerField(default=0)
    views_count = models.PositiveIntegerField(default=0)
    featured = models.BooleanField(default=False)
    last_stock_update = models.DateTimeField(auto_now=True)
    # Statistics fields
    total_sales = models.PositiveIntegerField(default=0)
    total_revenue = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0.00
    )
    # Draft functionality
    is_draft = models.BooleanField(default=False)
    last_sale_date = models.DateTimeField(null=True, blank=True)

    objects = ProductQuerySet.as_manager()

    # average_rating = models.DecimalField(
    #     max_digits=3,
    #     decimal_places=2,
    #     default=0.00
    # )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['title']),
            models.Index(fields=['slug']),
            models.Index(fields=['created_at']),
            models.Index(fields=['price']),
            models.Index(fields=['stock']),
        ]

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        if 'reserved_stock' in field_names:
            instance._reserved_stock_at_load = instance.reserved_stock
        return instance

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        fields = kwargs.get('fields', args[1] if len(args) > 1 else None)
        if fields is None or 'reserved_stock' in fields:
            # Keep the "written only when changed" baseline in sync.
            self._reserved_stock_at_load = self.reserved_stock

    def save(self, *args, **kwargs):
        """
        Save the product instance. If the slug is not set, it
        is automatically generated from the title. Also validates
        that reserved stock does not exceed total stock.

        ``reserved_stock`` is only mutated by the reservation primitives
        (``reserve_stock``/``release_stock``) with targeted ``UPDATE``s, so a
        save never writes back the value loaded earlier in memory: a
        reservation may have happened since. It is written only when it was
        explicitly changed on this instance.

        Raises:
            ValidationError: If reserved stock exceeds total stock.
        """
        if not self.slug:
            base_slug = slugify(self.title)
            unique_slug = base_slug
            counter = 1
            while Product.objects.filter(slug=unique_slug).exists():
                unique_slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = unique_slug

        # Validate stock levels
        if self.reserved_stock > self.stock:
            raise ValidationError("Reserved stock cannot exceed total stock")

        adding = self._state.adding
        if not adding:
            update_fields = kwargs.get('update_fields')
            reserved_untouched = (
                getattr(self, '_reserved_stock_at_load', None)
                == self.reserved_stock
            )
            if reserved_untouched:
                if update_fields is None:
                    kwargs['update_fields'] = [
                        field.name
                        for field in self._meta.concrete_fields
                        if field.name != 'reserved_stock'
                        and not field.primary_key
                    ]
                else:
                    update_fields = [
                        name for name in update_fields
                        if name != 'reserved_stock'
                    ]
                    if not update_fields:
                        return
                    kwargs['update_fields'] = update_fields

        super().save(*args, **kwargs)
        if adding:
            # Behave like a freshly loaded instance from now on: a later save
            # must not write back this (possibly stale) reserved_stock.
            self._reserved_stock_at_load = self.reserved_stock

    def __str__(self):
        """
        Returns a string representation of the product, which is
        the title of the product.

        Returns:
            str: The string representation of the product.
        """
        return self.title

    @property
    def available_stock(self):
        """Get available stock (total - reserved)"""
        return max(0, self.stock - self.reserved_stock)

    def is_in_stock(self):
        """Check if product is in stock"""
        return self.available_stock > 0

    def reserve_stock(self, quantity=1):
        """Reserve product stock"""
        if quantity > self.available_stock:
            raise ValidationError("Not enough stock available")
        success = Product.objects.filter(
            id=self.id,
            stock__gte=F('reserved_stock') + quantity
        ).update(
            reserved_stock=F('reserved_stock') + quantity,
            last_stock_update=timezone.now()
        )
        if success:
            self.refresh_from_db()
            logger.info(f"Reserved {quantity} units of product {self.id}")
            return True
        return False

    def release_stock(self, quantity=1):
        """Release reserved stock"""
        if quantity > self.reserved_stock:
            raise ValidationError("Cannot release more stock than reserved")
        success = Product.objects.filter(
            id=self.id,
            reserved_stock__gte=quantity
        ).update(
            reserved_stock=F('reserved_stock') - quantity,
            last_stock_update=timezone.now()
        )
        if success:
            self.refresh_from_db()
            logger.info(f"Released {quantity} units of product {self.id}")
            return True
        return False

    def update_stock(self, quantity):
        """Update total stock with validation.

        The check against ``reserved_stock`` runs in the database, so a
        stale in-memory copy can neither bypass it nor overwrite a
        concurrent reservation.
        """
        if quantity < 0:
            raise ValidationError("Stock cannot be negative")
        updated = Product.objects.filter(
            id=self.id,
            reserved_stock__lte=quantity,
        ).update(
            stock=quantity,
            last_stock_update=timezone.now(),
        )
        if not updated:
            raise ValidationError("New stock level cannot be less than reserved stock")
        self.stock = quantity
        self.refresh_from_db(
            fields=['stock', 'reserved_stock', 'last_stock_update']
        )
        logger.info(f"Updated stock to {quantity} for product {self.id}")

    def increment_views(self):
        """Increment product view count"""
        Product.objects.filter(id=self.id).update(
            views_count=F('views_count') + 1
        )

    @property
    def average_rating(self):
        """Get average product rating, preferring a ``with_stats`` annotation."""
        if hasattr(self, '_average_rating'):
            return self._average_rating or 0
        return self.reviews.aggregate(models.Avg('rating'))['rating__avg'] or 0

    @property
    def review_count(self):
        """Get total number of reviews, preferring a ``with_stats`` annotation."""
        if hasattr(self, '_review_count'):
            return self._review_count or 0
        return self.reviews.count()

    def clean(self):
        """Additional model validation"""
        if self.price <= 0:
            raise ValidationError({'price': 'Price must be greater than zero'})
        if self.stock < 0:
            raise ValidationError({'stock': 'Stock cannot be negative'})
        if self.reserved_stock > self.stock:
            raise ValidationError({'reserved_stock': 'Reserved stock cannot exceed total stock'})
