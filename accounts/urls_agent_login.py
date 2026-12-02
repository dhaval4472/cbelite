from django.urls import path

from accounts.views import agent_login

urlpatterns = [path('', agent_login, name='agent_login')]
