from django.urls import path

from company import views

urlpatterns = [
    path('', views.home, name='company_home'),
    path('regions/', views.region_list, name='region_list'),
    path('regions/<int:pk>/toggle/', views.region_toggle, name='region_toggle'),
    path('offices/', views.office_list, name='office_list'),
    path('offices/<int:pk>/toggle/', views.office_toggle, name='office_toggle'),
    path('roles/', views.role_list, name='role_list'),
    path('roles/<int:pk>/toggle/', views.role_toggle, name='role_toggle'),
]
