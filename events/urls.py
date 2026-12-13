from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

app_name = 'events'

router = SimpleRouter()
router.register('events', views.CalendarEventViewSet, basename='calendar-event')

urlpatterns = [
    path('', include(router.urls)),
]
