import logging
import uuid

from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.db.models import Q
from rest_framework import permissions, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated

from users.pagination import CamelCasePagination
from users.permissions import TwoFactorVerified

from ..models import Review
from ..serializers_marketplace import (
    ReviewSerializer,
)

logger = logging.getLogger(__name__)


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

