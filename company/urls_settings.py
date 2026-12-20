from django.urls import path

from company import settings_views as views

urlpatterns = [
    path('', views.settings_home, name='settings_home'),
    path('deal-types/', views.deal_type_list, name='deal_type_list'),
    path('deal-types/add/', views.deal_type_create, name='deal_type_create'),
    path('deal-types/<int:pk>/edit/', views.deal_type_edit, name='deal_type_edit'),
    path('deal-types/<int:pk>/delete/', views.deal_type_archive, name='deal_type_archive'),
]
