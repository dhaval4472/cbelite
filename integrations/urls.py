from django.urls import path

from integrations import views

urlpatterns = [
    path('google/', views.google_status, name='google_status'),
    path('google/connect/', views.google_connect, name='google_connect'),
    path('google/callback/', views.google_callback, name='google_callback'),
    path('google/disconnect/', views.google_disconnect, name='google_disconnect'),
    path('google/sync/', views.google_sync_now, name='google_sync_now'),
    path(
        'google/conflicts/<int:pk>/review/', views.conflict_review,
        name='google_conflict_review',
    ),
    path('calendar/', views.calendar_events, name='calendar_events'),
    path(
        'calendar/<int:pk>/edit/', views.calendar_event_edit,
        name='calendar_event_edit',
    ),
    path(
        'calendar/<int:pk>/cancel/', views.calendar_event_cancel,
        name='calendar_event_cancel',
    ),
]
