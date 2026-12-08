from django.urls import path

from accounts import views

urlpatterns = [
    path('', views.AdminAccountListView.as_view(), name='admin_list'),
    path('add/', views.admin_create, name='admin_add'),
    path('<int:pk>/edit/', views.admin_edit, name='admin_edit'),
    path('<int:pk>/password/', views.admin_set_password, name='admin_set_password'),
    path('<int:pk>/toggle/', views.admin_toggle, name='admin_toggle'),
]
