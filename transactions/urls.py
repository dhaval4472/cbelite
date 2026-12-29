from django.urls import path

from transactions import views

urlpatterns = [
    path('', views.FileListView.as_view(), name='file_list'),
    path('agent-created/', views.AgentCreatedFileListView.as_view(), name='agent_created_files'),
    path('add/', views.file_create, name='file_add'),
    path('notice/read/', views.file_notice_read, name='file_notice_read'),
    path('message-updates/', views.file_message_updates, name='file_message_updates'),
    path('<int:pk>/messages/read/', views.file_messages_read, name='file_messages_read'),
    path('payload/', views.payload_queue, name='payload_queue'),
    path('payload/send/', views.payload_send, name='payload_send'),
    path('<int:pk>/payload/', views.queue_payload, name='queue_payload'),
    path('payload/<int:pk>/complete/', views.complete_payload, name='complete_payload'),
    path('<int:pk>/', views.file_detail, name='file_detail'),
    path('<int:pk>/listing/', views.listing_update, name='listing_update'),
    path('<int:pk>/edit/', views.file_edit, name='file_edit'),
    path('<int:pk>/status/', views.file_status_change, name='file_status_change'),
    path('<int:pk>/acceptance-date/', views.file_acceptance_date_update, name='file_acceptance_date_update'),
    path('<int:pk>/payout-review/', views.file_payout_review, name='file_payout_review'),
    path('<int:pk>/void/', views.file_void, name='file_void'),
    path('<int:pk>/cancel/', views.file_cancel, name='file_cancel'),
    path('<int:pk>/reactivate/', views.file_reactivate, name='file_reactivate'),
    path(
        '<int:pk>/assign-file-number/', views.file_assign_number,
        name='file_assign_number',
    ),
    path(
        '<int:pk>/messages/<str:kind>/<int:comment_pk>/delete/',
        views.file_message_delete, name='file_message_delete',
    ),
    path(
        '<int:pk>/internal-comments/', views.file_internal_comment_post,
        name='file_internal_comment_post',
    ),
    path(
        '<int:pk>/internal-comments/print/', views.file_internal_comments_print,
        name='file_internal_comments_print',
    ),
    path('<int:pk>/finalize/', views.file_finalize, name='file_finalize'),
    path('<int:pk>/approve/', views.file_approve, name='file_approve'),
    path(
        '<int:pk>/request-corrections/', views.file_request_corrections,
        name='file_request_corrections',
    ),
    path('<int:pk>/trust/<str:kind>/<int:entry_pk>/copy/', views.trust_attach_copy, name='trust_attach_copy'),
    path('<int:pk>/payout-issue/', views.flag_payout_issue, name='flag_payout_issue'),
    path('<int:pk>/review-comment/', views.file_review_comment, name='file_review_comment'),
    path(
        '<int:pk>/review-finalize/', views.file_review_finalize,
        name='file_review_finalize',
    ),
    path(
        '<int:pk>/review-comments/<int:comment_pk>/resolve/',
        views.file_review_comment_resolve, name='file_review_comment_resolve',
    ),
    path('<int:pk>/complete/', views.file_complete, name='file_complete'),
    path(
        '<int:pk>/reopen-completion/', views.file_reopen_completion,
        name='file_reopen_completion',
    ),
    path(
        '<int:pk>/conditions/add/', views.file_condition_add,
        name='file_condition_add',
    ),
    path(
        '<int:pk>/conditions/<int:condition_pk>/delete/',
        views.file_condition_delete, name='file_condition_delete',
    ),
    path(
        '<int:pk>/conditions/<int:condition_pk>/update/',
        views.file_condition_update, name='file_condition_update',
    ),
    path(
        '<int:pk>/allocations/', views.file_allocation_save,
        name='file_allocation_save',
    ),
    path('<int:pk>/payout-push/', views.file_payout_push, name='file_payout_push'),
    path('<int:pk>/trust/cheque-preview/', views.trust_cheque_preview, name='trust_cheque_preview'),
    path('<int:pk>/cheque-preview/', views.file_cheque_preview, name='file_cheque_preview'),
    path(
        '<int:pk>/payouts/<int:payout_pk>/correction/',
        views.file_payout_correction, name='file_payout_correction',
    ),
    path('<int:pk>/details/', views.file_details_update, name='file_details_update'),
    path('<int:pk>/trust-record/', views.trust_record_update, name='trust_record_update'),
    path('<int:pk>/trust/deposit/<int:deposit_pk>/correct/', views.trust_deposit_correct, name='trust_deposit_correct'),
    path('<int:pk>/trust/deposit/', views.trust_deposit_save, name='trust_deposit_save'),
    path(
        '<int:pk>/trust/deposit/<int:deposit_pk>/delete/',
        views.trust_deposit_delete, name='trust_deposit_delete',
    ),
    path('<int:pk>/trust/balance/', views.trust_balance_save, name='trust_balance_save'),
    path(
        '<int:pk>/trust/balance/<int:payment_pk>/delete/',
        views.trust_balance_delete, name='trust_balance_delete',
    ),
    path('<int:pk>/trust/payout/', views.trust_payout_save, name='trust_payout_save'),
    path(
        '<int:pk>/trust/payout/<int:payout_pk>/delete/',
        views.trust_payout_delete, name='trust_payout_delete',
    ),
    path(
        '<int:pk>/trust/commission-payout/start/',
        views.commission_payout_start, name='commission_payout_start',
    ),
    path(
        '<int:pk>/trust/commission-payout/recalculate/',
        views.commission_payout_recalculate, name='commission_payout_recalculate',
    ),
    path(
        '<int:pk>/trust/commission-payout/payment/',
        views.commission_payout_payment_save, name='commission_payout_payment_save',
    ),
    path(
        '<int:pk>/trust/outside-brokerage/',
        views.trust_outside_brokerage_save, name='trust_outside_brokerage_save',
    ),
    path(
        '<int:pk>/trust/outside-brokerage/agreement/',
        views.trust_outside_agreement_save, name='trust_outside_agreement_save',
    ),
    path('<int:pk>/trust/profile/', views.trust_profile_save, name='trust_profile_save'),
    path('<int:pk>/trust/hold/', views.trust_hold_toggle, name='trust_hold_toggle'),
    path(
        '<int:pk>/trust/deposit/<int:deposit_pk>/clear/',
        views.trust_deposit_clear, name='trust_deposit_clear',
    ),
    path(
        '<int:pk>/trust/deposit/<int:deposit_pk>/reverse/',
        views.trust_deposit_reverse, name='trust_deposit_reverse',
    ),
    path(
        '<int:pk>/trust/balance/<int:payment_pk>/clear/',
        views.trust_balance_clear, name='trust_balance_clear',
    ),
    path(
        '<int:pk>/trust/balance/<int:payment_pk>/reverse/',
        views.trust_balance_reverse, name='trust_balance_reverse',
    ),
    path(
        '<int:pk>/trust/<str:kind>/<int:entry_pk>/void/',
        views.trust_entry_void, name='trust_entry_void',
    ),
    path(
        '<int:pk>/trust/payout/<int:payout_pk>/clear/',
        views.trust_payout_clear, name='trust_payout_clear',
    ),
    path(
        '<int:pk>/trust/payout/<int:payout_pk>/reverse/',
        views.trust_payout_reverse, name='trust_payout_reverse',
    ),
    path(
        '<int:pk>/trust/commission-receipt/',
        views.trust_non_trust_receipt_save, name='trust_non_trust_receipt_save',
    ),
    path(
        '<int:pk>/trust/commission-receipt/<int:receipt_pk>/',
        views.trust_non_trust_receipt_save, name='chequing_receipt_change',
    ),
    path(
        '<int:pk>/trust/receipt/<str:kind>/<int:entry_pk>/',
        views.trust_receipt, name='trust_receipt',
    ),
    path(
        '<int:pk>/trust/receipt/<str:kind>/<int:entry_pk>/pdf/',
        views.trust_receipt_pdf, name='trust_receipt_pdf',
    ),
    path(
        '<int:pk>/trust/receipt/<str:kind>/<int:entry_pk>/copy/',
        views.trust_receipt_copy, name='trust_receipt_copy',
    ),
    path(
        '<int:pk>/trust/attachment/<str:kind>/<int:entry_pk>/',
        views.trust_attachment_download, name='trust_attachment_download',
    ),
    path(
        '<int:pk>/financial-summary/',
        views.file_financial_summary, name='file_financial_summary',
    ),
    path(
        '<int:pk>/trust-summary/',
        views.file_financial_summary, name='trust_summary',
    ),
    path('<int:pk>/workspace/template/', views.workspace_apply_template, name='workspace_apply_template'),
    path('<int:pk>/workspace/tasks/add/', views.workspace_task_add, name='workspace_task_add'),
    path(
        '<int:pk>/workspace/tasks/<int:task_pk>/',
        views.workspace_task_update, name='workspace_task_update',
    ),
    path(
        '<int:pk>/workspace/documents/upload/',
        views.workspace_document_upload, name='workspace_document_upload',
    ),
    path(
        '<int:pk>/workspace/documents/<int:document_pk>/download/',
        views.workspace_document_download, name='workspace_document_download',
    ),
    path(
        '<int:pk>/workspace/people/add/',
        views.workspace_participant_add, name='workspace_participant_add',
    ),
]
