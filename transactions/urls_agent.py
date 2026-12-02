from django.urls import path

from transactions import views

urlpatterns = [
    path('', views.AgentFileListView.as_view(), name='agent_files'),
    path('<int:pk>/', views.agent_file_detail, name='agent_file_detail'),
]
