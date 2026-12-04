from django.urls import path

from billing import views

# Included under /files/<pk>/billing/
urlpatterns = [
    path('edit/', views.billing_edit, name='billing_edit'),
    path('preview/', views.billing_preview, name='billing_preview'),
    path(
        'deduction/<int:agent_pk>/', views.billing_deduction_update,
        name='billing_deduction_update',
    ),
]
