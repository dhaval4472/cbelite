from django.urls import path

from transactions import views

urlpatterns = [
    path('', views.FileListView.as_view(), name='file_list'),
    path('add/', views.file_create, name='file_add'),
    path('<int:pk>/', views.file_detail, name='file_detail'),
    path('<int:pk>/edit/', views.file_edit, name='file_edit'),
    path('<int:pk>/finalize/', views.file_finalize, name='file_finalize'),
    path('<int:pk>/details/', views.file_details_update, name='file_details_update'),
    path('<int:pk>/trust-record/', views.trust_record_update, name='trust_record_update'),
]
