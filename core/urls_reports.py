from django.urls import path

from core.views import TrustAccountReportView

urlpatterns = [
    path('trust-account/', TrustAccountReportView.as_view(), name='trust_account_report'),
]
