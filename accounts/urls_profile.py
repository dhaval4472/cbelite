from django.urls import path

from accounts.views import MyProfileView, change_my_password

urlpatterns = [
    path('', MyProfileView.as_view(), name='my_profile'),
    path('password/', change_my_password, name='my_profile_password'),
]
