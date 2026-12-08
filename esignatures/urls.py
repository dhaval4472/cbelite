from django.urls import path

from . import views

urlpatterns = [
    path('', views.dashboard, name='esignature_dashboard'),
    path('new/', views.request_create, name='esignature_create'),
    path('<uuid:pk>/', views.request_detail, name='esignature_detail'),
    path('<uuid:pk>/prepare/', views.request_prepare, name='esignature_prepare'),
    path('<uuid:pk>/fields/', views.fields_save, name='esignature_fields_save'),
    path('<uuid:pk>/send/', views.request_send, name='esignature_send'),
    path('<uuid:pk>/original/', views.original_document, name='esignature_original'),
    path('<uuid:pk>/completed/', views.completed_document, name='esignature_completed'),
    path('<uuid:pk>/certificate/', views.completion_certificate, name='esignature_certificate'),
]
