from django.urls import path

from accounts.views import MyProfileView, update_my_status

urlpatterns = [
    path('', MyProfileView.as_view(), name='my_profile'),
    path('status/', update_my_status, name='my_profile_status'),
]
