from django.urls import path

from crm import views

urlpatterns = [
    path('', views.crm_home, name='crm_home'),
    path('contacts/', views.contact_list, name='crm_contact_list'),
    path('contacts/add/', views.contact_create, name='crm_contact_add'),
    path('contacts/<int:pk>/', views.contact_detail, name='crm_contact_detail'),
    path('contacts/<int:pk>/edit/', views.contact_edit, name='crm_contact_edit'),
    path(
        'contacts/import/google/', views.google_contacts_import_start,
        name='crm_google_import_start',
    ),
    path(
        'contacts/import/google/<int:pk>/', views.google_contacts_import_review,
        name='crm_google_import_review',
    ),
    path('leads/', views.lead_list, name='crm_lead_list'),
    path('leads/add/', views.lead_create, name='crm_lead_add'),
    path('leads/<int:pk>/', views.lead_detail, name='crm_lead_detail'),
    path('leads/<int:pk>/edit/', views.lead_edit, name='crm_lead_edit'),
    path('activities/add/', views.activity_create, name='crm_activity_add'),
    path('activities/<int:pk>/edit/', views.activity_edit, name='crm_activity_edit'),
    path(
        'activities/<int:pk>/complete/', views.activity_complete,
        name='crm_activity_complete',
    ),
    path(
        'activities/<int:pk>/reopen/', views.activity_reopen,
        name='crm_activity_reopen',
    ),
    path('summary/', views.admin_summary, name='crm_admin_summary'),
]
