import json

from django.contrib import admin, messages
from django.contrib.admin.exceptions import NotRegistered
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.admin.options import IS_POPUP_VAR, ActionLocation
from django.contrib.contenttypes.models import ContentType
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

from .models import CustomUser, Student, UserProfile
from .services import (
    ProtectedUserError,
    anonymize_user,
    deactivate_user,
    delete_user,
)


# Register your models here.
@admin.register(CustomUser)
class CustomUserAdmin(admin.ModelAdmin):
    list_display = ('first_name', 'last_name', 'email', 'username', 'user_type')
    list_filter = ('user_type', 'date_joined', )
    search_fields = ('first_name', 'last_name', 'username')
    ordering = ('-date_joined',)
    actions = ('deactivate_users', 'anonymize_users', 'delete_users')

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        # The stock delete_selected action reports success even when
        # financial history blocks part of the queryset.
        actions = super().get_actions(request, action_location)
        actions.pop('delete_selected', None)
        return actions

    @admin.action(description='Deactivate selected users (keep all records)')
    def deactivate_users(self, request, queryset):
        count = 0
        for user in queryset:
            deactivate_user(user)
            count += 1
        self.message_user(request, f'{count} user(s) deactivated and signed out.')

    @admin.action(description='Anonymize selected users (keep financial records)')
    def anonymize_users(self, request, queryset):
        count = 0
        for user in queryset:
            anonymize_user(user)
            count += 1
        self.message_user(request, f'{count} user(s) anonymized.')

    @admin.action(description='Delete selected users (blocked by financial history)')
    def delete_users(self, request, queryset):
        deleted = blocked = 0
        for user in queryset:
            try:
                delete_user(user)
                deleted += 1
            except ProtectedUserError:
                blocked += 1
        self.message_user(request, f'{deleted} user(s) deleted.', messages.SUCCESS)
        if blocked:
            self.message_user(
                request,
                f'{blocked} user(s) kept: protected financial/order records '
                'exist. Deactivate or anonymize them instead.',
                messages.WARNING,
            )

    def log_deletions(self, request, queryset):
        # delete_view() logs the deletion before delete_model() runs, so a
        # protected user would get a deletion entry even though it is kept.
        # Defer the entries until the delete actually succeeds; capture the pk
        # and repr now because a deleted instance loses its pk.
        request._pending_deletion_log = [(obj.pk, str(obj)) for obj in queryset]

    def delete_model(self, request, obj):
        try:
            delete_user(obj)
        except ProtectedUserError as exc:
            # delete_view() reports success after delete_model() no matter
            # what; response_delete() shows this warning instead.
            request._protected_user_delete = str(exc)
            return
        pending = getattr(request, '_pending_deletion_log', [])
        request._pending_deletion_log = None
        content_type = ContentType.objects.get_for_model(
            self.model, for_concrete_model=False
        )
        LogEntry.objects.bulk_create([
            LogEntry(
                user_id=request.user.pk,
                content_type=content_type,
                object_id=object_id,
                object_repr=object_repr[:200],
                action_flag=DELETION,
            )
            for object_id, object_repr in pending
        ])

    def response_delete(self, request, obj_display, obj_id):
        blocked = getattr(request, '_protected_user_delete', None)
        if blocked is None:
            return super().response_delete(request, obj_display, obj_id)
        if IS_POPUP_VAR in request.POST:
            # The popup must not dismiss the object as deleted: report it as
            # unchanged so the opener keeps its option.
            return TemplateResponse(
                request,
                self.popup_response_template
                or [
                    f'admin/{self.opts.app_label}/{self.opts.model_name}/popup_response.html',
                    f'admin/{self.opts.app_label}/popup_response.html',
                    'admin/popup_response.html',
                ],
                {
                    'popup_response_data': json.dumps({
                        'action': 'change',
                        'value': str(obj_id),
                        'obj': str(obj_display),
                        'new_value': str(obj_display),
                    }),
                },
            )
        self.message_user(request, blocked, messages.WARNING)
        return HttpResponseRedirect(
            reverse(
                f'admin:{self.opts.app_label}_{self.opts.model_name}_changelist',
                current_app=self.admin_site.name,
            )
        )

    def delete_queryset(self, request, queryset):
        # Same guarantee for any code path that still calls the stock delete.
        for user in queryset:
            try:
                delete_user(user)
            except ProtectedUserError:
                continue


class StudentAdmin(admin.ModelAdmin):
    list_display = ('user', 'student_id', 'university', 'created_at')
    list_filter = ('university', 'created_at')
    search_fields = ['user__first_name', 'user__last_name', 'user__email', 'student_id', 'university']
    readonly_fields = ('created_at', 'updated_at')
    fieldsets = (
        ('Student Information', {
            'fields': ('user', 'student_id', 'university', 'bio', 'phone_number', 'date_of_birth')
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user')

try:
    admin.site.unregister(Student)
except NotRegistered:
    pass
admin.site.register(Student, StudentAdmin)

admin.site.register(UserProfile)
