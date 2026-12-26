from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from accounts.views import (
    AgentHomeView, AgentPerformanceView, agent_email_change_confirm, agent_email_verify,
    agent_income_goal, agent_invite_accept, agent_reminder_action,
)
from core import views as core_views

urlpatterns = [
    path('', core_views.home, name='home'),
    path('admin-login/', include('accounts.urls_admin_login')),
    path('agent-login/', include('accounts.urls_agent_login')),
    path(
        'agent-invite/<uidb64>/<token>/', agent_invite_accept,
        name='agent_invite_accept',
    ),
    path(
        'agent-email-change/<uidb64>/<token>/', agent_email_change_confirm,
        name='agent_email_change_confirm',
    ),
    path(
        'agent-email-verify/<uidb64>/<token>/', agent_email_verify,
        name='agent_email_verify',
    ),
    path('logout/', core_views.logout_view, name='logout'),
    path('overview/', include('core.urls_overview')),
    path('reports/', include('core.urls_reports')),
    path('my-reports/', include('core.urls_agent_reports')),
    path('file-suggestions/', core_views.file_suggestions, name='file_suggestions'),
    path('address-suggestions/', core_views.address_suggestions, name='address_suggestions'),
    path('address-suggestions/google/', core_views.google_address_lookup, name='google_address_lookup'),
    path('agents/', include('agents.urls')),
    path('settings/', include('company.urls_settings')),
    path('company/', include('company.urls')),
    path('task-templates/', include('transactions.urls_templates')),
    path('manage-admins/', include('accounts.urls_admins')),
    path('files/<int:pk>/contacts/', include('contacts.urls')),
    path('files/<int:pk>/billing/', include('billing.urls')),
    path('files/', include('transactions.urls')),
    path('my-home/performance/', AgentPerformanceView.as_view(), name='agent_performance'),
    path('my-home/', AgentHomeView.as_view(), name='agent_home'),
    path(
        'my-home/actions/', agent_reminder_action, name='agent_reminder_action',
    ),
    path('my-home/goal/', agent_income_goal, name='agent_income_goal'),
    path('my-files/', include('transactions.urls_agent')),
    path('my-profile/', include('accounts.urls_profile')),
    path('crm/', include('crm.urls')),
    path('integrations/', include('integrations.urls')),
    path('health/', core_views.health, name='health'),
]

if settings.TECH_ADMIN_ENABLED:
    urlpatterns += [path('django-admin/', admin.site.urls)]
