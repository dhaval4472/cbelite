from django.urls import path

from transactions import views

urlpatterns = [
    path('', views.AgentFileListView.as_view(), name='agent_files'),
    path('add/', views.agent_file_create, name='agent_file_create'),
    path('voided/', views.AgentVoidedFileListView.as_view(), name='agent_voided_files'),
    path('<int:pk>/', views.agent_file_detail, name='agent_file_detail'),
    path('<int:pk>/edit/', views.agent_file_edit, name='agent_file_edit'),
    path('<int:pk>/submit/', views.agent_file_submit, name='agent_file_submit'),
    path('<int:pk>/delete/', views.agent_file_delete, name='agent_file_delete'),
    path('<int:pk>/void/', views.agent_file_void, name='agent_file_void'),
    path(
        '<int:pk>/calendar-dates/', views.agent_file_calendar_dates,
        name='agent_file_calendar_dates',
    ),
    path('<int:pk>/reply/', views.file_review_reply, name='file_review_reply'),
]
