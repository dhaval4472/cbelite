from django.urls import path

from agents import views

urlpatterns = [
    path('', views.AgentListView.as_view(), name='agent_list'),
    path('add/', views.agent_create, name='agent_add'),
    path('<int:pk>/edit/', views.agent_edit, name='agent_edit'),
    path('<int:pk>/delete/', views.agent_delete, name='agent_delete'),
    path('<int:pk>/password/', views.set_agent_password, name='agent_set_password'),
]
