from django.urls import path

from crm import views

urlpatterns = [
    path('contacts/<int:pk>/link-file/', views.contact_link_file, name='crm_contact_link_file'),
    path('', views.crm_home, name='crm_home'),
    path('contacts/', views.contact_list, name='crm_contact_list'),
    path('contacts/add/', views.contact_create, name='crm_contact_add'),
    path('contacts/from-draft/', views.contact_from_draft, name='crm_contact_from_draft'),
    path('contacts/<int:pk>/', views.contact_detail, name='crm_contact_detail'),
    path('contacts/<int:pk>/notes/<int:note_pk>/delete/', views.contact_note_delete, name='crm_contact_note_delete'),
    path('contacts/<int:pk>/notes/', views.contact_note_add, name='crm_contact_note_add'),
    path('contacts/<int:pk>/edit/', views.contact_edit, name='crm_contact_edit'),
    path(
        'contacts/<int:pk>/status/', views.contact_status_update,
        name='crm_contact_status',
    ),
    path('contacts/<int:pk>/delete/', views.contact_delete, name='crm_contact_delete'),
    path(
        'contacts/<int:pk>/activity/', views.contact_activity_create,
        name='crm_contact_activity_add',
    ),
    path(
        'contacts/<int:pk>/follow-up/add/', views.contact_followup_create,
        name='crm_contact_followup_add',
    ),
    path(
        'contacts/<int:pk>/recurrence/', views.contact_recurrence_set,
        name='crm_contact_recurrence_set',
    ),
    path(
        'contacts/<int:pk>/recurrence/action/', views.contact_recurrence_action,
        name='crm_contact_recurrence_action',
    ),
    path(
        'contacts/<int:pk>/calendar/', views.contact_reminder_calendar,
        name='crm_contact_reminder_calendar',
    ),
    path('levels/<str:level>/calendar/', views.level_calendar, name='crm_level_calendar'),
    path('open-houses/', views.open_house_list, name='crm_open_house_list'),
    path('open-houses/<int:pk>/', views.open_house_event, name='crm_open_house_event'),
    path('open-houses/<int:pk>/sign-in/', views.visitor_sign_in, name='crm_visitor_sign_in'),
    path('open-houses/add/', views.open_house_create, name='crm_open_house_add'),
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
    path(
        'activities/<int:pk>/postpone/', views.activity_postpone,
        name='crm_activity_postpone',
    ),
    path('summary/', views.admin_summary, name='crm_admin_summary'),
]
