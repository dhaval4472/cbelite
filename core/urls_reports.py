from django.urls import path

from core.views import (
    ReportsHomeView, TrustAccountReportView, TrustComplianceReportView,
    TrustTrialBalancePrintView, TrustTrialBalanceView, VolumeReportPdfView,
    VolumeReportView, quickbooks_reconciliation_download,
    quickbooks_reconciliation_history_download,
    quickbooks_reconciliation_save, trust_deadline_correction,
    trust_holiday_update, trust_migration_review_save,
    trust_period_lock_update, trust_portal_balance_preview,
)

urlpatterns = [
    path('', ReportsHomeView.as_view(), name='reports_home'),
    path('trust-account/', TrustAccountReportView.as_view(), name='trust_account_report'),
    path('trial-balance/', TrustTrialBalanceView.as_view(), name='trust_trial_balance'),
    path('trust-compliance/', TrustComplianceReportView.as_view(), name='trust_compliance_report'),
    path('trust-compliance/period-lock/', trust_period_lock_update, name='trust_period_lock_update'),
    path('trust-compliance/reconciliation/', quickbooks_reconciliation_save, name='quickbooks_reconciliation_save'),
    path('trust-compliance/reconciliation/<int:pk>/download/', quickbooks_reconciliation_download, name='quickbooks_reconciliation_download'),
    path('trust-compliance/reconciliation/history/<int:pk>/download/', quickbooks_reconciliation_history_download, name='quickbooks_reconciliation_history_download'),
    path('trust-compliance/holidays/', trust_holiday_update, name='trust_holiday_update'),
    path('trust-compliance/deadline-correction/', trust_deadline_correction, name='trust_deadline_correction'),
    path('trust-compliance/migration-review/', trust_migration_review_save, name='trust_migration_review_save'),
    path('trust-compliance/portal-balance/', trust_portal_balance_preview, name='trust_portal_balance_preview'),
    path(
        'trial-balance/print/',
        TrustTrialBalancePrintView.as_view(),
        name='trust_trial_balance_print',
    ),
    path('volume/', VolumeReportView.as_view(), name='volume_report'),
    path('volume/pdf/', VolumeReportPdfView.as_view(), name='volume_report_pdf'),
]
