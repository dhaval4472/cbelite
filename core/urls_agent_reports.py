from django.urls import path

from core import agent_report_views as views

urlpatterns = [
    path('gst/', views.agent_gst_report_view, name='agent_gst_report'),
    path('commission/', views.agent_upcoming_commission_view, name='agent_commission_report'),
    path('period/', views.agent_period_report_view, name='agent_period_report'),
]
