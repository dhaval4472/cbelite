from django.urls import path

from billing import views

# Included under /files/<pk>/billing/
urlpatterns = [
    path('edit/', views.billing_edit, name='billing_edit'),
    path('preview/', views.billing_preview, name='billing_preview'),
    path('clear-trust/', views.billing_clear_trust_account, name='billing_clear_trust_account'),
    path('waivers/add/', views.billing_waiver_add, name='billing_waiver_add'),
    path('waivers/<int:waiver_pk>/remove/', views.billing_waiver_remove, name='billing_waiver_remove'),
    path(
        'deduction/<int:agent_pk>/', views.billing_deduction_update,
        name='billing_deduction_update',
    ),
    path(
        'cap-deal/<int:agent_pk>/', views.billing_cap_deal_save,
        name='billing_cap_deal_save',
    ),
]
