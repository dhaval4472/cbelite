from django.urls import path

from accounts.views import (
    MyProfileView, agent_account_settings, agent_email_add, agent_email_resend,
    agent_payout_notification_dismiss, agent_payout_notification_open,
    change_my_password, dismiss_agent_onboarding, notification_preferences,
)

urlpatterns = [
    path('', MyProfileView.as_view(), name='my_profile'),
    path('password/', change_my_password, name='my_profile_password'),
    path('notifications/', notification_preferences, name='notification_preferences'),
    path('notifications/<int:pk>/open/', agent_payout_notification_open, name='agent_payout_notification_open'),
    path('notifications/<int:pk>/dismiss/', agent_payout_notification_dismiss, name='agent_payout_notification_dismiss'),
    path('account/', agent_account_settings, name='my_profile_account'),
    path('account/email/', agent_email_add, name='my_profile_email_add'),
    path('account/email/resend/', agent_email_resend, name='my_profile_email_resend'),
    path('account/skip/', dismiss_agent_onboarding, name='agent_onboarding_dismiss'),
]
