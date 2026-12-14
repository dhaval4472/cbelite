from django.urls import path

from accounts.views import MyProfileView, change_my_password, notification_preferences

urlpatterns = [
    path('', MyProfileView.as_view(), name='my_profile'),
    path('password/', change_my_password, name='my_profile_password'),
    path('notifications/', notification_preferences, name='notification_preferences'),
]
