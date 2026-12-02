from django.urls import path

from accounts.views import admin_login

urlpatterns = [path('', admin_login, name='admin_login')]
