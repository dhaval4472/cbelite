from django.urls import path

from agents import views

urlpatterns = [
    path('', views.AgentListView.as_view(), name='agent_list'),
    path('add/', views.agent_create, name='agent_add'),
    path('<int:pk>/edit/', views.agent_edit, name='agent_edit'),
    path('<int:pk>/delete/', views.agent_delete, name='agent_delete'),
    path('<int:pk>/password/', views.set_agent_password, name='agent_set_password'),
    path('<int:pk>/invite/resend/', views.resend_agent_invite, name='agent_invite_resend'),
    path('<int:pk>/email/', views.agent_email_change_request, name='agent_email_change'),
    path(
        '<int:pk>/email/resend/', views.agent_email_change_resend,
        name='agent_email_change_resend',
    ),
    path(
        '<int:pk>/email/cancel/', views.agent_email_change_cancel,
        name='agent_email_change_cancel',
    ),
    path('<int:pk>/access/', views.agent_toggle_access, name='agent_toggle_access'),
]
