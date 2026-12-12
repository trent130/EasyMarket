from rest_framework import viewsets, filters, status, permissions
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from django.db.models import Q
from django.http import Http404
from products.models import Product
from products.serializers import ProductListSerializer
from users.permissions import IsStudentOrAdmin


class TextbookConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'Multiple textbook listings share this ISBN; use the listing id.'
    default_code = 'multiple_textbook_listings'


class TextbookSerializer(ProductListSerializer):
    """Textbook serializer: the seller is assigned by the view, never by the client."""

    class Meta(ProductListSerializer.Meta):
        read_only_fields = ['student']


class IsTextbookOwnerOrAdmin(permissions.BasePermission):
    """Only the seller owning the textbook (or an admin) may modify it."""

    def has_object_permission(self, request, view, obj):
        if request.user.is_staff or request.user.user_type == 'admin':
            return True
        seller = getattr(request.user, 'student_profile', None)
        return seller is not None and obj.student_id == seller.id


class TextbookViewSet(viewsets.ModelViewSet):
    """ViewSet for textbook-specific operations"""
    serializer_class = TextbookSerializer
    permission_classes = [IsAuthenticatedOrReadOnly]
    lookup_field = 'isbn'
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['title', 'author', 'isbn', 'course_code', 'subject']
    ordering_fields = ['created_at', 'price', 'title']
    ordering = ['-created_at']

    def get_queryset(self):
        """Get publicly visible textbooks (products with ISBN).

        For write actions the owning seller can also reach their own drafts
        and inactive listings, without exposing anyone else's.
        """
        queryset = Product.objects.visible().filter(
            isbn__isnull=False
        ).exclude(isbn='')

        if self.action in ['update', 'partial_update', 'destroy']:
            seller = getattr(self.request.user, 'student_profile', None)
            if seller is not None:
                queryset = Product.objects.filter(
                    Q(is_active=True, is_draft=False) | Q(student=seller)
                ).filter(isbn__isnull=False).exclude(isbn='')

        # Filter by parameters
        title = self.request.query_params.get('title')
        subject = self.request.query_params.get('subject')
        condition = self.request.query_params.get('condition')
        exchange_option = self.request.query_params.get('exchangeOption')
        course_code = self.request.query_params.get('course_code')

        if title:
            queryset = queryset.filter(title__icontains=title)
        if subject:
            queryset = queryset.filter(subject__icontains=subject)
        if condition:
            queryset = queryset.filter(condition=condition)
        if exchange_option:
            queryset = queryset.filter(exchange_option=exchange_option)
        if course_code:
            queryset = queryset.filter(course_code__icontains=course_code)

        return queryset

    def get_permissions(self):
        """Set permissions based on action"""
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsStudentOrAdmin(), IsTextbookOwnerOrAdmin()]
        return super().get_permissions()

    def get_object(self):
        """Resolve a textbook by ISBN without assuming ISBN is unique.

        ISBN identifies a book, not a listing, so several sellers may list the
        same book. Write actions are scoped to the requesting seller's own
        listing; reads return the newest publicly visible listing.
        """
        isbn = self.kwargs.get(self.lookup_field)
        queryset = self.filter_queryset(self.get_queryset()).filter(isbn=isbn)

        if self.action in ('update', 'partial_update', 'destroy'):
            seller = getattr(self.request.user, 'student_profile', None)
            if seller is None:
                raise Http404
            queryset = queryset.filter(student=seller)
            if queryset.count() > 1:
                raise TextbookConflict()
            obj = queryset.first()
        else:
            obj = queryset.order_by('-created_at', 'id').first()

        if obj is None:
            raise Http404
        self.check_object_permissions(self.request, obj)
        return obj

    def perform_create(self, serializer):
        seller = getattr(self.request.user, 'student_profile', None)
        if seller is None:
            raise PermissionDenied('A seller profile is required to create textbooks.')
        serializer.save(student=seller)

    @action(detail=False, methods=['get'])
    def search(self, request):
        """Search textbooks with filters"""
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response({
            'results': serializer.data,
            'total': queryset.count(),
            'page': 1
        })

    @action(detail=False, methods=['get'])
    def course_codes(self, request):
        """Get list of unique course codes"""
        codes = Product.objects.visible().filter(
            course_code__isnull=False
        ).exclude(
            course_code=''
        ).values_list('course_code', flat=True).distinct()

        return Response(list(codes))

    @action(detail=True, methods=['get'])
    def lookup(self, request, isbn=None):
        """Lookup textbook by ISBN (newest visible listing)."""
        textbook = Product.objects.visible().filter(
            isbn=isbn
        ).order_by('-created_at', 'id').first()
        if textbook is None:
            return Response(
                {'error': 'Textbook not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        serializer = self.get_serializer(textbook)
        return Response(serializer.data)
