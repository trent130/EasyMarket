from django.contrib import admin

from .models import CalendarEvent


@admin.register(CalendarEvent)
class CalendarEventAdmin(admin.ModelAdmin):
    list_display = ('title', 'user', 'date', 'event_type', 'product')
    list_filter = ('event_type', 'date')
    search_fields = ('title', 'description', 'user__username', 'user__email')
