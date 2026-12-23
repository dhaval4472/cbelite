from django.urls import path

from contacts import views

# Included under /files/<pk>/contacts/ — contacts are managed within a file.
urlpatterns = [
    path('<int:fc_pk>/remove/', views.file_contact_remove, name='file_contact_remove'),
    path('add/', views.file_contact_add, name='file_contact_add'),
    path('picker/', views.contact_picker, name='contact_picker'),
    path('<int:fc_pk>/edit/', views.file_contact_edit, name='file_contact_edit'),
]
