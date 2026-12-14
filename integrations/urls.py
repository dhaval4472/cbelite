from django.urls import path

from integrations import views

urlpatterns = [
    path('google/', views.google_status, name='google_status'),
    path('google/connect/', views.google_connect, name='google_connect'),
    path('google/callback/', views.google_callback, name='google_callback'),
    path('google/disconnect/', views.google_disconnect, name='google_disconnect'),
    path('calendar/', views.calendar_events, name='calendar_events'),
]
