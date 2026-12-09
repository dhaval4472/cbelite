from django.urls import path

from core.views import (
    ReportsHomeView, TrustAccountReportView, TrustTrialBalancePrintView,
    TrustTrialBalanceView, VolumeReportPdfView, VolumeReportView,
)

urlpatterns = [
    path('', ReportsHomeView.as_view(), name='reports_home'),
    path('trust-account/', TrustAccountReportView.as_view(), name='trust_account_report'),
    path('trial-balance/', TrustTrialBalanceView.as_view(), name='trust_trial_balance'),
    path(
        'trial-balance/print/',
        TrustTrialBalancePrintView.as_view(),
        name='trust_trial_balance_print',
    ),
    path('volume/', VolumeReportView.as_view(), name='volume_report'),
    path('volume/pdf/', VolumeReportPdfView.as_view(), name='volume_report_pdf'),
]
