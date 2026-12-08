from django.urls import path

from . import views

urlpatterns = [
    path('<str:token>/', views.sign, name='esignature_sign'),
    path('<str:token>/document/', views.signing_document, name='esignature_signing_document'),
]
