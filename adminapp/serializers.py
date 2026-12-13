
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Sum
from django.urls import reverse
from rest_framework import serializers

from orders.models import Order
from products.models import Product

from .models import AuditLog, Report, SystemSettings, VerificationRequest

CustomUser = get_user_model()

# Roles an administrator may assign through the user management API. The
# public signup flow is separate and still refuses to mint admins.
ADMIN_MANAGED_USER_TYPES = ('customer', 'student', 'admin')


class AdminDashboardSerializer(serializers.Serializer):
    """Serializer for admin dashboard data"""
    total_users = serializers.IntegerField()
    total_products = serializers.IntegerField()
    total_orders = serializers.IntegerField()
    total_revenue = serializers.DecimalField(max_digits=12, decimal_places=2)
    pending_verifications = serializers.IntegerField()
    pending_reports = serializers.IntegerField()
    pending_orders = serializers.IntegerField()
    active_users = serializers.IntegerField()
    recent_users = serializers.ListField()
    recent_orders = serializers.ListField()
    revenue_chart = serializers.ListField()
    user_growth_chart = serializers.ListField()


class AdminUserSerializer(serializers.ModelSerializer):
    """Serializer for user management"""
    full_name = serializers.SerializerMethodField()
    products_count = serializers.SerializerMethodField()
    orders_count = serializers.SerializerMethodField()
    total_spent = serializers.SerializerMethodField()
    last_login_display = serializers.SerializerMethodField()
    
    class Meta:
        model = CustomUser
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name',
            'full_name', 'user_type', 'is_active', 'is_staff',
            'date_joined', 'last_login', 'last_login_display',
            'products_count', 'orders_count', 'total_spent'
        ]
    
    def get_full_name(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip()
    
    def get_products_count(self, obj):
        try:
            return obj.student.products.count()
        except Exception:
            return 0
    
    def get_orders_count(self, obj):
        return obj.order_set.count()
    
    def get_total_spent(self, obj):
        total = obj.order_set.aggregate(total=Sum('total_amount'))['total']
        return float(total) if total else 0.0
    
    def get_last_login_display(self, obj):
        if obj.last_login:
            return obj.last_login.strftime('%Y-%m-%d %H:%M')
        return 'Never'


class AdminUserSummarySerializer(serializers.ModelSerializer):
    """Compact user payload returned by the admin user create/detail API."""

    class Meta:
        model = CustomUser
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name',
            'user_type', 'is_active', 'date_joined',
        ]


class AdminUserCreateSerializer(serializers.Serializer):
    """Validate and create a user from the admin dashboard.

    ``user_type`` is the role source of truth: an account created as an
    admin also gets ``is_staff`` so it can actually use the admin API.
    ``is_superuser`` is never granted here.
    """

    username = serializers.CharField(max_length=50)
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True)
    first_name = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    last_name = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    user_type = serializers.ChoiceField(choices=ADMIN_MANAGED_USER_TYPES)

    def validate_username(self, value):
        if CustomUser.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError('A user with this username already exists.')
        return value

    def validate_email(self, value):
        if CustomUser.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return value

    def validate(self, attrs):
        candidate = CustomUser(
            username=attrs['username'],
            email=attrs['email'],
            first_name=attrs.get('first_name', ''),
            last_name=attrs.get('last_name', ''),
        )
        try:
            validate_password(attrs['password'], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)})
        return attrs

    def create(self, validated_data):
        if validated_data.get('user_type') == 'admin':
            validated_data['is_staff'] = True
        return CustomUser.objects.create_user(**validated_data)


class AdminUserUpdateSerializer(serializers.Serializer):
    """Fields an administrator may change on an existing account."""

    user_type = serializers.ChoiceField(choices=ADMIN_MANAGED_USER_TYPES, required=False)
    is_active = serializers.BooleanField(required=False)
    first_name = serializers.CharField(max_length=50, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=50, required=False, allow_blank=True)

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {'non_field_errors': ['Expected a JSON object.']}
            )
        unknown = sorted(set(data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError(
                {field: ['Unknown field.'] for field in unknown}
            )
        return super().to_internal_value(data)


class AdminRecentOrderUserSerializer(serializers.ModelSerializer):
    """Minimal user representation embedded in recent dashboard orders."""

    class Meta:
        model = CustomUser
        fields = ['id', 'username', 'email']


class AdminRecentOrderSerializer(serializers.ModelSerializer):
    """Recent order for the dashboard, with the user expanded to an object."""

    user = AdminRecentOrderUserSerializer(read_only=True)
    items_count = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'reference', 'user', 'total_amount', 'status',
            'payment_method', 'payment_status', 'created_at', 'updated_at',
            'items_count',
        ]

    def get_items_count(self, obj):
        return obj.items.count()


class AdminProductSerializer(serializers.ModelSerializer):
    """Serializer for product management"""
    student_name = serializers.CharField(source='student.user.username', read_only=True)
    category_name = serializers.CharField(source='category.name', read_only=True)
    reports_count = serializers.SerializerMethodField()
    
    class Meta:
        model = Product
        fields = [
            'id', 'title', 'slug', 'price', 'student', 'student_name',
            'category', 'category_name', 'condition', 'stock',
            'is_active', 'created_at', 'views_count', 'total_sales',
            'reports_count'
        ]
    
    def get_reports_count(self, obj):
        return Report.objects.filter(
            report_type='product',
            object_id=str(obj.id),
            status='pending'
        ).count()


class AdminOrderSerializer(serializers.ModelSerializer):
    """Serializer for order management"""
    user_name = serializers.CharField(source='user.username', read_only=True)
    items_count = serializers.SerializerMethodField()
    
    class Meta:
        model = Order
        fields = [
            'id', 'reference', 'user', 'user_name', 'total_amount',
            'status', 'payment_method', 'payment_status',
            'created_at', 'updated_at', 'items_count'
        ]
    
    def get_items_count(self, obj):
        return obj.items.count()


class SystemSettingsSerializer(serializers.ModelSerializer):
    """Serializer for system settings"""
    class Meta:
        model = SystemSettings
        fields = [
            'maintenance_mode', 'registration_enabled', 'max_file_size',
            'allowed_file_types', 'notification_settings', 'site_name',
            'contact_email', 'contact_phone', 'updated_at'
        ]


class AuditLogSerializer(serializers.ModelSerializer):
    """Serializer for audit logs"""
    user_name = serializers.SerializerMethodField()

    def get_user_name(self, obj):
        # Audit logs outlive their user (SET_NULL on delete).
        return obj.user.username if obj.user else None

    class Meta:
        model = AuditLog
        fields = [
            'id', 'user', 'user_name', 'action', 'model_name',
            'object_id', 'object_repr', 'changes', 'ip_address',
            'timestamp'
        ]


class ReportSerializer(serializers.ModelSerializer):
    """Serializer for reports"""
    reporter_name = serializers.CharField(source='reporter.username', read_only=True)
    handled_by_name = serializers.CharField(source='handled_by.username', read_only=True)
    
    class Meta:
        model = Report
        fields = [
            'id', 'reporter', 'reporter_name', 'report_type', 'object_id',
            'reason', 'status', 'admin_notes', 'handled_by', 'handled_by_name',
            'created_at', 'resolved_at'
        ]


class VerificationRequestSerializer(serializers.ModelSerializer):
    """Serializer for verification requests"""
    user_name = serializers.CharField(source='user.username', read_only=True)
    reviewed_by_name = serializers.CharField(source='reviewed_by.username', read_only=True)
    document_file = serializers.SerializerMethodField()

    class Meta:
        model = VerificationRequest
        fields = [
            'id', 'user', 'user_name', 'document_type', 'document_file',
            'additional_info', 'status', 'admin_notes', 'reviewed_by',
            'reviewed_by_name', 'submitted_at', 'reviewed_at'
        ]

    def get_document_file(self, obj):
        """Return the staff-only download URL, never the raw media path."""
        if not obj.document_file:
            return None
        url = reverse('admin_verification_document', args=[obj.id])
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request else url


class AnalyticsSerializer(serializers.Serializer):
    """Serializer for analytics data"""
    metric = serializers.CharField()
    period = serializers.CharField()
    data = serializers.ListField()
    total = serializers.FloatField()
    growth_rate = serializers.FloatField()


class SystemHealthSerializer(serializers.Serializer):
    """Serializer for system health data"""
    database_status = serializers.CharField()
    cache_status = serializers.CharField()
    storage_usage = serializers.DictField()
    memory_usage = serializers.DictField()
    active_users = serializers.IntegerField()
    system_load = serializers.FloatField()
    uptime = serializers.CharField()
