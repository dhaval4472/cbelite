from django.urls import path

from accounts.views import (
    agent_forgot_password, agent_login, agent_password_reset_confirm,
)

urlpatterns = [
    path('', agent_login, name='agent_login'),
    path('forgot-password/', agent_forgot_password, name='agent_forgot_password'),
    path(
        'reset/<uidb64>/<token>/', agent_password_reset_confirm,
        name='agent_password_reset_confirm',
    ),
]
