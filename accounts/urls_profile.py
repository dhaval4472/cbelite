from django.urls import path

from accounts.views import MyProfileView, change_my_password, update_my_status

urlpatterns = [
    path('', MyProfileView.as_view(), name='my_profile'),
    path('password/', change_my_password, name='my_profile_password'),
    path('status/', update_my_status, name='my_profile_status'),
]
