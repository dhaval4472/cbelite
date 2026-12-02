from django.urls import path

from core.views import OverviewView

urlpatterns = [
    path('', OverviewView.as_view(), name='overview'),
]
