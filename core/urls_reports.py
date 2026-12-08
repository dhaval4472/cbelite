from django.urls import path

from core.views import (
    ReportsHomeView, TrustAccountReportView, TrustTrialBalancePrintView,
    TrustTrialBalanceView,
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
]
