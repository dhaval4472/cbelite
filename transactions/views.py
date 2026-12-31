from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import ListView

from billing.forms import BillingSideForm, MonthlyDueDeductionForm
from billing.models import FileMonthlyDueDeduction
from billing.services import (
    apply_file_cap_charge, billing_accessible, billing_completion_messages,
    billing_is_draft_state, billing_sides_summary, billing_totals_summary,
    cap_posted, cap_spec_mode, ensure_billing_sides, financial_action_state,
    office_breakdown_summary, office_breakdowns, refresh_file_commission,
    refresh_sale_price_drafts, side_completion_reason,
)
from company.permissions import (
    can_access_workspace, can_reactivate_file as user_can_reactivate_file,
    has_permission, is_broker, is_office_user,
)
from contacts.models import OFFICE_ROLE_CODES
from contacts.services import can_add_file_contacts, office_payer_names, sync_agent_contacts, sync_draft_contacts
from crm.models import CrmContact
from core.middleware import HIDDEN_WORKSPACE_TABS
from core.mixins import AdminRequiredMixin, AgentRequiredMixin
from core.models import AuditLog
from core.money import format_cad_cents, from_cents, to_cents
from transactions.deal_types import deal_type_filter_choices
from transactions.deal_sheet import (
    payout_approval_state, set_acceptance_date, set_payout_broker_approval,
)
from transactions.models import DealType
from transactions.forms import (
    AgentDraftFileForm, AgentFileVoidForm, ApplyTemplateForm, CommissionPayoutPaymentForm,
    FileConditionFormSet, ListingForm, ListingOfferForm, ListingRenewalForm,
    FileConditionForm, FileDetailsForm, FileStatusReasonForm,
    NonTrustReceiptForm, OutsideBrokerageAgreementForm, OutsideBrokerageForm,
    QuickStatusForm,
    PayloadFilterForm, PayoutCorrectionForm, PayoutPushForm,
    ReviewFinalizeForm, TaskTemplateForm, TaskTemplateItemForm,
    TransactionFileForm, TrustBalancePaymentForm, TrustBalanceRecordForm,
    PostedDepositForm, TrustDepositForm, TrustFileProfileForm, TrustPayoutForm,
    WorkspaceDocumentForm, WorkspaceParticipantForm, WorkspaceTaskActionForm,
    WorkspaceTaskCreateForm,
)
from transactions.models import (
    AgentFileAction, AgentPayout, FileAgentAllocation, FileAgentAssignment,
    FileCondition, FileInternalComment, FileReviewComment, NonTrustReceipt, OutsideBrokerageAgreement,
    OutsideBrokeragePayment, PayloadItem,
    SplitWaiver, TaskTemplate, TaskTemplateItem, TransactionFile,
    TrustBalancePayment, TrustDeposit, TrustFileProfile, TrustPayout,
    WorkspaceDocument, WorkspaceParticipant, WorkspaceTask,
)
from integrations.calendar_actions import (
    CalendarActionError, build_ics, google_write_available, prepare_calendar_actions,
)
from transactions.history import file_history_events
from transactions.trust_workflow import (
    allocate_receipt_number, authorized_builder_lawyer_name,
    authorized_buyer_deposit_transfer_name,
    builder_lawyer_authorized_names,
    buyer_deposit_transfer_figures, buyer_deposit_transfer_recipient_map,
    cleared_available_cents, close_trust_file,
    deposit_deadline, file_trust_summary, financial_shortfall_state,
    holiday_configuration_warnings, record_outside_brokerage_agreement,
    reconciliation_configuration_warnings,
    create_refund_allocations, mark_balance_payment_cleared,
    mark_deposit_cleared, mark_payout_cleared, period_is_locked,
    post_trust_payout, reconcile_to_quickbooks, record_non_trust_receipt,
    chequing_receipts_editable, correct_chequing_receipt,
    refund_deposit_for_payee, refund_plan_for_payment, refund_primary_fields,
    release_trust_hold, reviewed_workflow_enabled, reverse_balance_payment,
    correct_trust_deposit, reverse_deposit_nsf, reverse_payout, set_trust_hold,
    trust_close_balance_message, trust_profile_for, void_trust_entry,
    _all_refund_sources,
    validate_trust_credit_fields, validate_trust_payout_fields,
)
from transactions.trust_exports import (
    build_csv_bytes, build_pdf_bytes, build_xlsx_bytes,
)
from transactions.operations import (
    agent_allocations_plan, agent_payout_status, approve_and_finalize_file,
    complete_file, correct_agent_payout, file_completion_blockers, pending_bank_clearance,
    payout_push_preview, plan_file_payout, push_file_payout, reopen_file_completion,
    save_agent_allocation, sync_file_assignments, void_agent_draft_file,
)
from transactions.services import (
    NEW_HOME_WORKFLOWS, WORKFLOW_BUYER_NEW_HOME, WORKFLOW_BUYER_RESALE,
    allocate_file_number, agent_payout_progress_summary, apply_task_template,
    buyer_commission_collection_summary, commission_payout_summary,
    current_lawyer_receipts, duplicate_address_matches, file_calendar_date_events, files_for_agent, files_for_user,
    notify_file_message, unread_file_messages,
    file_notices, pending_agent_review_queryset, price_comparison, validate_file_number,
    latest_agent_payment, listing_brokerage_transfer_applies, record_trust_payout,
    recalculate_commission_payout, record_workspace_event, side_agent_lists,
    pending_payout_issue, resale_settlement, start_commission_payout, sync_opening_trust_deposit,
    RECEIVING_BROKERAGE_NAME, transaction_workflow, trust_debit_balance_error,
    trust_entry_payer_display, trust_history_rows,
    trust_opening_breakdown, trust_payment_balance_error, trust_transactions,
    change_file_status, editable_file_status_choices, file_finalization_blockers,
    file_status_change_summary, unresolved_file_conditions, previous_offer_unsettled,
    may_manage_listing, archive_listing_offer, expire_listing, expired_listing_actions, file_accessible_by,
    void_file_blocker, workspace_participants, workspace_task_progress,
)


FILE_DATE_FIELDS = {
    'offer_date': 'Offer date',
    'condition_removal_date': 'Condition removal',
    'possession_date': 'Possession date',
}
DEFAULT_FILE_DATE_FIELD = 'offer_date'


def _format_filter_date(value):
    """Month name, day and year without platform-specific strftime flags."""
    return f'{value:%b} {value.day}, {value.year}'


def _parse_date_filter(request, name, label):
    """Return (date, error) for one optional ISO date input."""
    raw = (request.GET.get(name) or '').strip()
    if not raw:
        return None, ''
    value = parse_date(raw)
    if value is None:
        return None, f'"{raw}" is not a valid {label} date. Use the date picker.'
    return value, ''


def _file_date_filters(request, allow_dates):
    """Parse the admin date range. Returns a context dict used by both views."""
    field = DEFAULT_FILE_DATE_FIELD
    date_from = date_to = None
    error = ''

    if allow_dates:
        requested = request.GET.get('date_field') or DEFAULT_FILE_DATE_FIELD
        if requested in FILE_DATE_FIELDS:
            field = requested
        date_from, from_error = _parse_date_filter(request, 'date_from', 'From')
        date_to, to_error = _parse_date_filter(request, 'date_to', 'To')
        if from_error or to_error:
            error = from_error or to_error
        elif date_from and date_to and date_from > date_to:
            error = 'The From date must be on or before the To date.'
        if error:
            # A range that cannot be trusted is not applied; the list stays
            # complete and the message explains what to fix.
            date_from = date_to = None

    has_date_filter = bool(date_from or date_to)
    if date_from and date_to:
        summary = f'{FILE_DATE_FIELDS[field]}: {_format_filter_date(date_from)} – {_format_filter_date(date_to)}'
    elif date_from:
        summary = f'{FILE_DATE_FIELDS[field]}: from {_format_filter_date(date_from)}'
    elif date_to:
        summary = f'{FILE_DATE_FIELDS[field]}: up to {_format_filter_date(date_to)}'
    else:
        summary = ''

    return {
        'date_field': field,
        'date_field_label': FILE_DATE_FIELDS[field],
        'date_from': date_from,
        'date_to': date_to,
        'date_error': error,
        'has_date_filter': has_date_filter,
        'date_filter_summary': summary,
    }


def _filtered_files(request, queryset, allow_dates=False, agent_mode=False):
    """Apply the shared search/status filters plus the admin-only date range."""
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')
    deal_type = request.GET.get('deal_type', '')
    if q:
        queryset = queryset.filter(
            Q(file_number__icontains=q) | Q(address__icontains=q)
            | Q(city__icontains=q) | Q(mls_no__icontains=q)
            | Q(agent__first_name__icontains=q) | Q(agent__last_name__icontains=q)
            | Q(agent_assignments__agent__first_name__icontains=q)
            | Q(agent_assignments__agent__last_name__icontains=q)
        ).distinct()
    if agent_mode and status == 'closed':
        queryset = queryset.filter(completed_at__isnull=False)
    elif status in dict(TransactionFile.STATUS_CHOICES):
        queryset = queryset.filter(status=status)
        if agent_mode and status in ('active', 'sold'):
            queryset = queryset.filter(completed_at__isnull=True)
    if deal_type and DealType.objects.filter(key=deal_type).exists():
        queryset = queryset.filter(deal_type=deal_type)

    dates = _file_date_filters(request, allow_dates)
    if dates['date_from']:
        queryset = queryset.filter(**{f"{dates['date_field']}__gte": dates['date_from']})
    if dates['date_to']:
        queryset = queryset.filter(**{f"{dates['date_field']}__lte": dates['date_to']})

    clear_params = {
        key: value for key, value in (
            ('q', q), ('status', status), ('deal_type', deal_type),
        ) if value
    }
    return queryset, {
        'q': q,
        'status': status,
        'deal_type': deal_type,
        'deal_type_choices': deal_type_filter_choices(agent_mode=agent_mode),
        **dates,
        'date_clear_query': urlencode(clear_params),
    }


class FileListView(AdminRequiredMixin, ListView):
    model = TransactionFile
    template_name = 'transactions/list.html'
    context_object_name = 'files'
    paginate_by = 12

    def get_queryset(self):
        self.show_voided = self.request.GET.get('show_voided') == '1'
        qs = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by',
        ).prefetch_related('agent_assignments__agent__user').filter(review_status='approved')
        qs = qs.annotate(has_pending_cheque=Exists(TrustPayout.pending_cheques().filter(file_id=OuterRef('pk'))))
        if self.show_voided:
            qs = qs.filter(status='void')
        else:
            qs = qs.exclude(status='void')
        qs, self.filters = _filtered_files(self.request, qs, allow_dates=True)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.filters)
        show_voided = getattr(self, 'show_voided', False)
        context['show_voided'] = show_voided
        context['quick_status_form'] = None if show_voided else QuickStatusForm()
        context['status_choices'] = [] if show_voided else [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        context['deal_type_choices'] = deal_type_filter_choices(agent_mode=False)
        context['date_fields'] = FILE_DATE_FIELDS
        context['is_admin_view'] = True
        context['add_url'] = reverse('file_add')
        context['add_label'] = 'Add File'
        context['agent_created_url'] = reverse('agent_created_files')
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'transactions/partials/file_results.html', context)
        return super().render_to_response(context, **response_kwargs)


def _inactive_listings():
    return Q(status='pending', review_status='draft', representation__in=['seller', 'dual'],
             offer_date__isnull=True) & (Q(listing_expiry__lte=timezone.localdate()) | Q(listing_withdrawn=True))


def _agent_voided_drafts(user):
    return files_for_agent(user.agent_profile).filter(
        created_by=user, status='void', review_status='draft', submitted_at__isnull=True,
    )


class AgentFileListView(AgentRequiredMixin, ListView):
    model = TransactionFile
    template_name = 'transactions/agent_list.html'
    context_object_name = 'files'
    paginate_by = 12

    def get_queryset(self):
        qs = files_for_user(self.request.user).select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by', 'reviewed_by',
        ).prefetch_related('agent_assignments__agent')
        qs = qs.prefetch_related('conditions')
        if self.request.GET.get('expired') == '1':
            qs = qs.filter(_inactive_listings())
        else:
            qs = qs.exclude(_inactive_listings())
        if self.request.GET.get('closed_year') == '1':
            qs = qs.filter(review_status='approved', status__in=['active', 'sold'],
                           billing_pushed_on__year=timezone.localdate().year)
        qs, self.filters = _filtered_files(self.request, qs, agent_mode=True)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.filters)
        context['status_choices'] = [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        context['status_choices'].append(('closed', 'Closed'))
        context['deal_type_choices'] = deal_type_filter_choices(agent_mode=True)
        context['show_review_status'] = True
        # The same file can be fully paid for one agent and still owe another.
        # Check only files on this page with a payment for this viewer.
        open_files = [file for file in context['files'] if file.is_finalized and not file.is_completed]
        paying = set(AgentPayout.objects.filter(
            file__in=open_files, agent__user=self.request.user, kind='payout',
        ).values_list('file_id', flat=True))
        for file in open_files:
            if file.pk in paying:
                progress = agent_payout_progress_summary(file, agent=self.request.user.agent_profile)
                if progress['posted_cents'] > 0:
                    file.agent_payment_stage = 'paid' if progress['fully_paid'] else 'partial'
        context['inactive_count'] = files_for_user(self.request.user).filter(_inactive_listings()).count()
        context['add_url'] = reverse('agent_file_create')
        context['add_label'] = 'New File'
        context['voided_file_count'] = _agent_voided_drafts(self.request.user).count()
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'transactions/partials/file_results.html', context)
        return super().render_to_response(context, **response_kwargs)


class AgentVoidedFileListView(AgentRequiredMixin, ListView):
    """Void files created by the signed-in agent, retained for history."""

    model = TransactionFile
    template_name = 'transactions/agent_voided_list.html'
    context_object_name = 'files'
    paginate_by = 12

    def get_queryset(self):
        return _agent_voided_drafts(self.request.user).select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by', 'reviewed_by', 'primary_crm_contact',
        ).order_by('-status_changed_at', '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'show_voided': True,
            'show_review_status': True,
            'is_admin_view': False,
            'add_url': reverse('agent_file_create'),
            'add_label': 'New File',
            'voided_file_count': self.get_queryset().count(),
        })
        return context

class AgentCreatedFileListView(AdminRequiredMixin, ListView):
    """Administrator review queue for files created by agents."""

    model = TransactionFile
    template_name = 'transactions/agent_created_list.html'
    context_object_name = 'files'
    paginate_by = 20

    def get_queryset(self):
        self.show_voided = self.request.GET.get('show_voided') == '1'
        qs = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by', 'reviewed_by', 'trust_profile',
        ).prefetch_related('agent_assignments__agent__user').filter(created_by__role='agent')
        qs = qs.annotate(has_pending_cheque=Exists(TrustPayout.pending_cheques().filter(file_id=OuterRef('pk'))))
        if self.show_voided:
            qs = qs.filter(status='void')
        else:
            qs = qs.exclude(status='void').exclude(review_status='approved')
        review = (self.request.GET.get('review') or '').strip()
        if review in dict(TransactionFile.REVIEW_STATUS_CHOICES):
            qs = qs.filter(review_status=review)
        qs, self.filters = _filtered_files(self.request, qs)
        self.review_filter = review
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.filters)
        context['status_choices'] = [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        context['review_filter'] = self.review_filter
        context['review_choices'] = TransactionFile.REVIEW_STATUS_CHOICES
        context['show_voided'] = getattr(self, 'show_voided', False)
        context['recent_actions'] = AgentFileAction.objects.select_related(
            'agent__user', 'actor',
        )[:40]
        base = TransactionFile.objects.filter(
            created_by__role='agent',
        ).exclude(status='void').exclude(review_status='approved')
        context['review_counts'] = {
            'all': base.count(),
            'draft': base.filter(review_status='draft').count(),
            'under_review': base.filter(review_status='under_review').count(),
            'corrections_requested': base.filter(
                review_status='corrections_requested',
            ).count(),
        }
        return context


def _address_warning_matches(request, form, exclude_pk=None):
    source = form.cleaned_data if getattr(form, 'is_valid', lambda: False)() else request.POST
    return duplicate_address_matches(
        source.get('address') or '',
        source.get('city') or '',
        source.get('postal_code') or '',
        exclude_pk=exclude_pk,
    )


def _make_condition_formset(request, transaction_file=None):
    """Return (formset, has_management_data) for the dynamic conditions grid.

    Older clients/tests that post the legacy date fields without the formset
    management fields still work; existing condition rows are left untouched.
    """
    from transactions.models import FileCondition
    queryset = (
        transaction_file.conditions.all()
        if transaction_file is not None and transaction_file.pk
        else FileCondition.objects.none()
    )
    if request.method == 'POST' and 'conditions-TOTAL_FORMS' in request.POST:
        return FileConditionFormSet(request.POST, queryset=queryset, prefix='conditions'), True
    return FileConditionFormSet(queryset=queryset, prefix='conditions'), False


def _refresh_condition_status(file):
    status = 'yes' if file.conditions.exists() else 'no'
    if file.conditions_status != status:
        file.conditions_status = status
        file.save(update_fields=['conditions_status'])


def _sync_condition_formset(formset, transaction_file, actor):
    """Persist added/edited/removed condition rows and audit each change."""
    if formset is None:
        return
    for condition_form in formset.forms:
        data = getattr(condition_form, 'cleaned_data', None)
        if not data:
            continue
        if data.get('DELETE'):
            existing = condition_form.instance
            if existing.pk:
                label = existing.display_name
                deadline = existing.deadline
                existing.delete()
                AuditLog.record(
                    actor, 'File condition removed', 'TransactionFile',
                    transaction_file.pk,
                    f'{transaction_file.file_label}: removed condition {label} due {deadline}.',
                )
            continue
        was_new = condition_form.instance.pk is None
        previous_removed = condition_form.initial.get('actual_removal_date')
        condition = condition_form.save(commit=False)
        condition.file = transaction_file
        if not condition.created_by_id:
            condition.created_by = actor
        if condition.actual_removal_date:
            if previous_removed != condition.actual_removal_date or was_new:
                condition.actual_removed_by = actor
                condition.actual_removed_at = timezone.now()
        else:
            condition.actual_removed_by = None
            condition.actual_removed_at = None
        condition.save()
        removal_note = (
            f'; actual removal {condition.actual_removal_date}'
            if condition.actual_removal_date else '; not yet removed'
        )
        if condition.extended_to or condition_form.initial.get('extended_to'):
            removal_note += f'; extension {condition_form.initial.get("extended_to") or "none"} to {condition.extended_to or "none"}'
        if was_new:
            AuditLog.record(
                actor, 'File condition added', 'FileCondition', condition.pk,
                f'{transaction_file.file_label}: {condition.display_name} due {condition.deadline}{removal_note}.',
            )
        else:
            AuditLog.record(
                actor, 'File condition updated', 'FileCondition', condition.pk,
                f'{transaction_file.file_label}: {condition.display_name} due {condition.deadline}{removal_note}.',
            )
    _refresh_condition_status(transaction_file)

def _file_message_label(transaction_file):
    return transaction_file.file_number or 'unnumbered draft'


def _safe_next_url(request):
    """Return a safe internal redirect target posted by the unsaved-changes Save action."""
    from django.utils.http import url_has_allowed_host_and_scheme
    raw = (request.POST.get('next') or '').strip()
    if raw and raw.startswith('/') and url_has_allowed_host_and_scheme(
        raw, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        return raw
    return ''


def _condition_formset_rows(condition_formset):
    rows = []
    for form in condition_formset.forms:
        data = getattr(form, 'cleaned_data', None)
        if not data:
            continue
        if data.get('DELETE'):
            continue
        if not data.get('condition_type'):
            continue
        rows.append((form, data))
    return rows


def _missing_review_dates(file):
    missing = []
    if not file.offer_date:
        missing.append('Offer written date')
    # The form may have cached the original profile before set_acceptance_date saved it.
    if not TrustFileProfile.objects.filter(file=file, acceptance_date__isnull=False).exists():
        missing.append('Offer accepted on')
    if not file.possession_date:
        missing.append('Possession date')
    if file.listing_status in ('Expired', 'Withdrawn'):
        missing.append('Reactivate the listing')
    if file.representation in ('seller', 'dual'):
        if not file.list_date:
            missing.append('List date')
        if not file.list_price_cents:
            missing.append('List price')
        if not file.sale_price_cents:
            missing.append('Sale price')
    for condition in unresolved_file_conditions(file):
        if condition.removed_late:
            missing.append(f'{condition.display_name} — extend the deadline through the actual removal date')
            continue
        label = f'{condition.display_name} — actual removal date'
        if condition.overdue:
            label += f' (overdue since {condition.effective_deadline}, check for an extension)'
        elif condition.extended_to:
            label += f' (extended to {condition.extended_to})'
        missing.append(label)
    return missing


def _save_draft_details(form, file, actor):
    form.sync_contacts(file)
    sync_draft_contacts(file, actor)
    _sync_trust_profile_deal_type(file)
    if 'acceptance_date' in form.data:
        set_acceptance_date(file, form.cleaned_data.get('acceptance_date'), actor=actor)
    _refresh_condition_status(file)


def _review_dates_redirect(file):
    return redirect(reverse('agent_file_detail', args=[file.pk]) + '?missing=1')


def _posted_unresolved_condition_count(condition_formset, file):
    existing = {item.pk: item for item in file.conditions.all()}
    for form in condition_formset.forms:
        if getattr(form, 'cleaned_data', {}).get('DELETE'):
            existing.pop(form.instance.pk, None)
    submitted = []
    for form, _ in _condition_formset_rows(condition_formset):
        existing.pop(form.instance.pk, None)
        submitted.append(form.instance)
    return sum(1 for condition in [*existing.values(), *submitted]
               if not condition.actual_removal_date or condition.removed_late)


def file_create(request):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    form = TransactionFileForm(request.POST or None, request.FILES or None)
    condition_formset, has_conditions_data = _make_condition_formset(request)
    matches = []
    if request.method == 'POST':
        matches = _address_warning_matches(request, form)
    confirmed = request.POST.get('confirm_duplicate_address') == '1'
    conditions_valid = condition_formset.is_valid() if has_conditions_data else True
    next_url = _safe_next_url(request)
    if request.method == 'POST' and form.is_valid() and conditions_valid:
        condition_rows = _condition_formset_rows(condition_formset) if has_conditions_data else []
        if form.cleaned_data.get('status') in {'active', 'sold'} and any(
            not row.instance.actual_removal_date or row.instance.removed_late for row, _ in condition_rows
        ):
            form.add_error(
                'status',
                'Record the actual removal date for every condition before creating this file '
                'as Finalized or Sold. Extend any deadline that was missed.',
            )
    if request.method == 'POST' and form.is_valid() and conditions_valid:
        if matches and not confirmed:
            form.add_error(
                None,
                'This property address already exists in the portal. Review the '
                'duplicate warning and confirm to create the file anyway.',
            )
        else:
            try:
                with transaction.atomic():
                    file = form.save(commit=False)
                    # Blank means the admin let the sequence choose a new number.
                    file.file_number = (
                        form.cleaned_data.get('file_number') or allocate_file_number()
                    )
                    file.created_by = request.user
                    file.conditions_status = 'no'
                    file.review_status = 'approved'
                    if file.status == 'active' and file.billing_pushed_on is None:
                        file.billing_pushed_on = timezone.localdate()
                    file.deal_type_review_flagged = False
                    if file.status == 'pending' and file.pending_date is None:
                        file.pending_date = timezone.localdate()
                    file.save()
                    if has_conditions_data:
                        _sync_condition_formset(condition_formset, file, request.user)
                    _sync_trust_profile_deal_type(file)
                    buyer_agents, seller_agents = form.side_assignment_agents()
                    sync_file_assignments(
                        file, buyer_agents=buyer_agents, seller_agents=seller_agents,
                        actor=request.user,
                    )
                    ensure_billing_sides(file)
                    sync_agent_contacts(file, actor=request.user)
                    if form.cleaned_data.get('acceptance_date'):
                        set_acceptance_date(
                            file, form.cleaned_data['acceptance_date'], actor=request.user,
                        )
                    sync_opening_trust_deposit(
                        file, actor=request.user, payer=form.cleaned_data.get('opening_payer'),
                        cheque_date=form.cleaned_data.get('opening_cheque_date'),
                        scan=form.cleaned_data.get('opening_scan'),
                    )
                    AuditLog.record(request.user, 'File created', 'TransactionFile', file.pk,
                                    f'{file.file_number} — {file.address}')
            except IntegrityError:
                # A concurrent create could take the same number between the form
                # check and the insert. Re-render with a readable field error.
                form.add_error('file_number', 'That file number was just used. Choose another.')
            else:
                messages.success(request, f'File {file.file_number} has been created.')
                if next_url:
                    return redirect(next_url)
                return redirect('file_detail', pk=file.pk)
    if request.method != 'GET' and not has_conditions_data:
        condition_formset, _ = _make_condition_formset(request)
    return render(request, 'transactions/file_form.html', {
        'form': form, 'title': 'Add File', 'submit_label': 'Save file',
        'duplicate_address_warning': bool(matches),
        'duplicate_address_matches': matches,
        'condition_formset': condition_formset,
    })


def file_edit(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status in {'void', 'cancelled'}:
        messages.error(
            request,
            'Voided or cancelled files cannot be edited here. '
            + ('Manage trust from the Trust tab.' if file.status == 'cancelled' else ''),
        )
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(
            request,
            'This file is Completed / 100% and locked against ordinary edits. '
            'Use the audited completion reopen action with a reason first.',
        )
        return redirect(f'{file.get_absolute_url()}?tab=details')
    previous_sale_price = file.sale_price_cents
    previous_status = file.status
    previous_status_label = file.get_status_display()
    form = TransactionFileForm(
        request.POST or None, instance=file,
        allow_file_number_assignment=not file.file_number,
    )
    condition_formset, has_conditions_data = _make_condition_formset(request, file)
    next_url = _safe_next_url(request)
    conditions_valid = condition_formset.is_valid() if has_conditions_data else True
    if request.method == 'POST' and form.is_valid() and conditions_valid:
        if form.cleaned_data.get('status') in {'active', 'sold'} and form.cleaned_data.get('status') != previous_status:
            if previous_offer_unsettled(file):
                form.add_error('status', 'Finish the previous offer refund and bank clearance before finalizing.')
            prospective_unresolved = _posted_unresolved_condition_count(condition_formset, file)
            if prospective_unresolved:
                form.add_error(
                    'status',
                    'Record the actual removal date for every condition before marking this file Finalized or Sold. '
                    'Extend any deadline that was missed.',
                )
    if request.method == 'POST' and form.is_valid() and conditions_valid:
        with transaction.atomic():
            assigned_number = (
                (form.cleaned_data.get('file_number') or '').strip()
                if 'file_number' in form.fields else ''
            )
            file = form.save()
            if file.status != previous_status:
                if file.status == 'active' and file.billing_pushed_on is None:
                    file.billing_pushed_on = timezone.localdate()
                    file.save(update_fields=['billing_pushed_on', 'updated_at'])
                if file.status == 'pending' and file.pending_date is None:
                    file.pending_date = timezone.localdate()
                    file.save(update_fields=['pending_date', 'updated_at'])
                AuditLog.record(
                    request.user, 'File status changed', 'TransactionFile', file.pk,
                    file_status_change_summary(file, previous_status_label),
                )
            if assigned_number and not file.file_number:
                file.file_number = assigned_number
                file.save(update_fields=['file_number', 'updated_at'])
                AuditLog.record(
                    request.user, 'File number assigned', 'TransactionFile', file.pk,
                    f'{assigned_number} assigned to {file.address}',
                )
            if has_conditions_data:
                _sync_condition_formset(condition_formset, file, request.user)
            else:
                _refresh_condition_status(file)
            if 'acceptance_date' in request.POST and form.cleaned_data.get('acceptance_date') != (
                file.trust_profile.acceptance_date if hasattr(file, 'trust_profile') else None
            ):
                set_acceptance_date(
                    file, form.cleaned_data.get('acceptance_date'), actor=request.user,
                )
            file.deal_type_review_flagged = False
            file.save(update_fields=['deal_type_review_flagged', 'updated_at'])
            _sync_trust_profile_deal_type(file)
            buyer_agents, seller_agents = form.side_assignment_agents()
            sync_file_assignments(
                file, buyer_agents=buyer_agents, seller_agents=seller_agents,
                actor=request.user,
            )
            changed_sides = ensure_billing_sides(file)
            sync_agent_contacts(file, actor=request.user)
            sync_opening_trust_deposit(file, actor=request.user)
            if billing_accessible(file):
                recalculated = (
                    previous_sale_price is None and file.sale_price_cents is not None
                    and refresh_sale_price_drafts(file, request.user)
                )
                if changed_sides or recalculated:
                    refresh_file_commission(file, actor=request.user)
            AuditLog.record(request.user, 'File updated', 'TransactionFile', file.pk,
                            f'{file.file_label} file information updated')
            if changed_sides:
                AuditLog.record(request.user, 'Billing side assignment updated', 'TransactionFile', file.pk,
                                f'{file.file_label} — refreshed {", ".join(changed_sides)} side assignment')
        messages.success(request, 'File information has been saved.')
        if next_url:
            return redirect(next_url)
        return redirect('file_detail', pk=file.pk)
    if request.method != 'GET' and not has_conditions_data:
        condition_formset, _ = _make_condition_formset(request, file)
    if request.GET.get('from') == 'detail' or request.POST.get('return_to') == 'details':
        context = _detail_context(request, file, False)
        context.update({
            'tab': 'details',
            'file_edit_form': form,
            'file_edit_condition_formset': condition_formset,
            'file_edit_editing': True,
        })
        return render(request, 'transactions/file_detail.html', context)
    return render(request, 'transactions/file_form.html', {
        'form': form, 'file': file, 'title': 'Edit File', 'submit_label': 'Save file',
        'condition_formset': condition_formset,
        'internal_comments': list(
            file.internal_comments.select_related('author').order_by('created_at', 'pk')
        ),
        'legacy_internal_note': (file.comments or '').strip(),
    })


def _status_change_file(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return None, redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.review_status != 'approved' or file.status not in {'pending', 'active', 'sold'}:
        messages.error(
            request,
            'Only approved files in Pending, Finalized or Sold status can be voided or cancelled.',
        )
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(
            request,
            'Completed / 100% files are locked. Reopen completion with a reason before voiding or cancelling.',
        )
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    return file, None


@require_POST
def file_void(request, pk):
    """Admin-only: mark a file void with a required reason, hiding it everywhere."""
    file, denied = _status_change_file(request, pk)
    if denied:
        return denied
    detail_url = f'{file.get_absolute_url()}?tab=details'
    form = FileStatusReasonForm(request.POST)
    blocker = void_file_blocker(file)
    if blocker:
        form.add_error(None, blocker)
    if form.is_valid():
        reason = form.cleaned_data['reason']
        previous_status_label = file.get_status_display()
        with transaction.atomic():
            file.status = 'void'
            file.status_reason = reason
            file.status_changed_at = timezone.now()
            file.status_changed_by = request.user
            file.save(update_fields=[
                'status', 'status_reason', 'status_changed_at',
                'status_changed_by', 'updated_at',
            ])
            AuditLog.record(
                request.user, 'File voided', 'TransactionFile', file.pk,
                f'{file.file_number} — {file.address}. Previous status: '
                f'{previous_status_label} → Void. Reason: {reason}',
            )
        messages.success(
            request,
            f'File {file.file_number} is now Void. It is hidden from normal '
            'lists, reports and agents.',
        )
        return redirect('file_list')
    messages.error(request, 'Please correct the void errors below.')
    context = _detail_context(request, file, False)
    context['tab'] = 'details'
    context['void_form'] = form
    context['void_editing'] = True
    return render(request, 'transactions/file_detail.html', context)


@require_POST
def file_cancel(request, pk):
    """Admin-only: cancel a file, keeping trust/report data available for return."""
    file, denied = _status_change_file(request, pk)
    if denied:
        return denied
    detail_url = f'{file.get_absolute_url()}?tab=details'
    form = FileStatusReasonForm(request.POST)
    if form.is_valid():
        reason = form.cleaned_data['reason']
        previous_status_label = file.get_status_display()
        with transaction.atomic():
            file.status = 'cancelled'
            file.status_reason = reason
            file.status_changed_at = timezone.now()
            file.status_changed_by = request.user
            file.save(update_fields=[
                'status', 'status_reason', 'status_changed_at',
                'status_changed_by', 'updated_at',
            ])
            from agents.cap_engine import cap_spec_enabled, reconcile_cancelled_file
            if cap_spec_enabled():
                reconcile_cancelled_file(
                    file, actor=request.user, reason=reason,
                    effective_date=timezone.localdate(),
                )
            AuditLog.record(
                request.user, 'File cancelled', 'TransactionFile', file.pk,
                f'{file.file_number} — {file.address}. Previous status: '
                f'{previous_status_label} → Cancelled. Reason: {reason}',
            )
        messages.success(
            request,
            f'File {file.file_number} is now Cancelled. Its trust records remain '
            'available so any cheque or payment can be returned.',
        )
        return redirect(detail_url)
    messages.error(request, 'Please correct the cancellation errors below.')
    context = _detail_context(request, file, False)
    context['tab'] = 'details'
    context['cancel_form'] = form
    context['cancel_editing'] = True
    return render(request, 'transactions/file_detail.html', context)


def _agent_draft_file(request, pk):
    """Return an agent-owned file or stop unauthorised access."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return None, redirect('agent_login')
    transaction_file = get_object_or_404(TransactionFile, pk=pk)
    if (
        transaction_file.created_by_id != request.user.id
        or not files_for_user(request.user).filter(pk=pk).exists()
    ):
        raise Http404
    return transaction_file, None


def _sync_trust_profile_deal_type(transaction_file):
    """Keep existing TrustFileProfile.deal_type in step with the file source."""
    profile = TrustFileProfile.objects.filter(file=transaction_file).first()
    if profile is None:
        return
    profile.deal_type = transaction_file.deal_type
    profile.side = transaction_file.representation
    if (
        transaction_file.deal_type == 'shay_homes'
        and transaction_file.representation in {'seller', 'dual'}
    ):
        profile.initial_deposit_held_by_builder = True
    profile.save(update_fields=[
        'deal_type', 'side', 'initial_deposit_held_by_builder', 'updated_at',
    ])


def _sync_agent_draft_assignments(transaction_file, agent, actor):
    """Keep creator as primary while preserving admin co-assignments on a draft."""
    existing = list(transaction_file.agent_assignments.select_related('agent'))
    side_lists = {'buyer': [], 'seller': []}
    primary_by_side = {
        'buyer': transaction_file.buyer_agent or transaction_file.agent,
        'seller': transaction_file.seller_agent or transaction_file.agent,
    }
    for side_name in ('buyer', 'seller'):
        if side_name == 'buyer' and transaction_file.representation == 'seller':
            continue
        if side_name == 'seller' and transaction_file.representation == 'buyer':
            continue
        primary = primary_by_side[side_name] or agent
        side_lists[side_name].append(primary)
        for row in existing:
            if row.side == side_name and row.agent not in side_lists[side_name]:
                side_lists[side_name].append(row.agent)
    sync_file_assignments(
        transaction_file, buyer_agents=side_lists['buyer'],
        seller_agents=side_lists['seller'], actor=actor,
    )


def _expire_saved_listing(file):
    # A date entered today or backdated must not wait for the next scheduled run.
    return file.listing_status == 'Expired' and expire_listing(file.pk)


def agent_file_create(request):
    """Agent-only creation of an unapproved draft assigned to themselves."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    agent = getattr(request.user, 'agent_profile', None)
    if agent is None:
        return redirect('agent_login')
    prefilled_contact = None
    initial = {}
    if request.method == 'GET':
        raw_contact = (request.GET.get('crm_contact') or '').strip()
        if raw_contact.isdecimal() and len(raw_contact) <= 18:
            prefilled_contact = CrmContact.objects.filter(
                pk=int(raw_contact), agent=agent,
                voided_at__isnull=True, archived_at__isnull=True,
            ).first()
            if prefilled_contact is not None:
                initial['primary_crm_contact'] = prefilled_contact.pk
                initial['primary_crm_contact_role'] = (
                    'seller' if request.GET.get('representation') == 'seller' else 'buyer'
                )
                initial['representation'] = initial['primary_crm_contact_role']
                previous = request.GET.get('previous', '')
                if previous.isdecimal() and len(previous) <= 18:
                    old = files_for_user(request.user).filter(pk=previous).first()
                    if old and (old.primary_crm_contact_id == prefilled_contact.pk or
                                old.crm_links.filter(contact=prefilled_contact).exists()):
                        initial.update(address=old.address, city=old.city, postal_code=old.postal_code)
    form = AgentDraftFileForm(request.POST or None, agent=agent, initial=initial)
    condition_formset, has_conditions_data = _make_condition_formset(request)
    matches = []
    if request.method == 'POST':
        matches = _address_warning_matches(request, form)
    confirmed = request.POST.get('confirm_duplicate_address') == '1'
    conditions_valid = condition_formset.is_valid() if has_conditions_data else True
    if request.method == 'POST' and form.is_valid() and conditions_valid and not form.errors:
        if matches and not confirmed:
            form.add_error(
                None,
                'This property address already exists in the portal. Review the '
                'duplicate warning and confirm to create the file anyway.',
            )
        else:
            with transaction.atomic():
                file = form.save(commit=False)
                # Agent-created files never receive an official number until
                # the office assigns one during review.
                file.file_number = None
                file.created_by = request.user
                file.review_status = 'draft'
                file.status = 'pending'
                if file.pending_date is None:
                    file.pending_date = timezone.localdate()
                file.deal_type_review_flagged = False
                file.submitted_at = None
                file.reviewed_by = None
                file.reviewed_at = None
                file.save()
                if has_conditions_data:
                    _sync_condition_formset(condition_formset, file, request.user)
                _save_draft_details(form, file, request.user)
                _sync_agent_draft_assignments(file, agent, request.user)
                ensure_billing_sides(file)
                sync_agent_contacts(file, actor=request.user)
                AgentFileAction.record(
                    file, 'created', actor=request.user, agent=agent,
                    detail=f'Draft created for {file.address}',
                )
                AuditLog.record(
                    request.user, 'Agent draft created', 'TransactionFile', file.pk,
                    f'Unnumbered draft — {file.address}',
                )
                if _expire_saved_listing(file):
                    return redirect('agent_file_detail', pk=file.pk)
            messages.success(request, 'Draft saved. You can edit it until you submit it for office review.')
            return redirect('agent_file_detail', pk=file.pk)
    if request.method != 'GET' and not has_conditions_data:
        condition_formset, _ = _make_condition_formset(request)
    return render(request, 'transactions/agent_file_form.html', {
        'form': form,
        'title': 'New draft' if not form.instance.pk else 'Edit draft',
        'duplicate_address_warning': bool(matches),
        # Do not reveal another client's file details to an agent.
        'duplicate_address_matches': [],
        'prefilled_contact': prefilled_contact,
        'condition_formset': condition_formset,
    })


@transaction.atomic
def agent_file_edit(request, pk):
    """Agent-only edit of their own draft."""
    transaction_file, denied = _agent_draft_file(request, pk)
    if denied:
        return denied
    if (transaction_file.review_status not in {'draft', 'corrections_requested'}
            or transaction_file.status != 'pending' or transaction_file.is_completed):
        messages.error(
            request,
            'This file has been submitted/finalized for review and can no longer be edited by an agent.',
        )
        return redirect('agent_file_detail', pk=transaction_file.pk)
    agent = getattr(request.user, 'agent_profile', None)
    if agent is None:
        return redirect('agent_login')
    form = AgentDraftFileForm(
        request.POST or None, instance=transaction_file, agent=agent,
    )
    submit_for_review = (
        request.method == 'POST' and request.POST.get('action') == 'submit_review'
    )
    condition_formset, has_conditions_data = _make_condition_formset(request, transaction_file)
    conditions_valid = condition_formset.is_valid() if has_conditions_data else True
    if request.method == 'POST' and form.is_valid() and conditions_valid and not form.errors:
        with transaction.atomic():
            file = form.save()
            # The agent can never set or alter an official file number.
            if transaction_file.file_number:
                file.file_number = transaction_file.file_number
            else:
                file.file_number = None
            file.save(update_fields=['file_number', 'updated_at'])
            if has_conditions_data:
                _sync_condition_formset(condition_formset, file, request.user)
            _save_draft_details(form, file, request.user)
            _sync_agent_draft_assignments(file, agent, request.user)
            ensure_billing_sides(file)
            sync_agent_contacts(file, actor=request.user)
            AgentFileAction.record(
                file, 'edited', actor=request.user, agent=agent,
                detail=(
                    f'Edited after correction request for {file.address}'
                    if file.review_status == 'corrections_requested'
                    else f'Draft edited for {file.address}'
                ),
            )
            AuditLog.record(
                request.user, 'Agent draft edited', 'TransactionFile', file.pk,
                f'{file.file_label} — {file.address}',
            )
            if _expire_saved_listing(file):
                return redirect('agent_file_detail', pk=file.pk)
        if submit_for_review:
            if _missing_review_dates(file):
                return _review_dates_redirect(file)
            _submit_agent_file(file, request.user, agent)
            messages.success(
                request,
                'File submitted for review. It is now read-only while an office administrator '
                'reviews it and assigns an official file number.',
            )
        else:
            messages.success(request, 'Draft saved.')
        return redirect('agent_file_detail', pk=file.pk)
    if request.method != 'GET' and not has_conditions_data:
        condition_formset, _ = _make_condition_formset(request, transaction_file)
    return render(request, 'transactions/agent_file_form.html', {
        'form': form,
        'file': transaction_file,
        'title': 'Edit draft',
        'conditions_pending': unresolved_file_conditions(transaction_file).exists(),
        'condition_formset': condition_formset,
    })


@transaction.atomic
def _submit_agent_file(transaction_file, actor, agent):
    """Shared atomic transition from editable draft/corrections to review queue."""
    resubmission = transaction_file.review_status == 'corrections_requested'
    now = timezone.now()
    transaction_file.review_status = 'under_review'
    transaction_file.submitted_at = now
    transaction_file.corrections_requested_at = None
    transaction_file.reviewed_by = None
    transaction_file.reviewed_at = None
    transaction_file.save(update_fields=[
        'review_status', 'submitted_at', 'corrections_requested_at',
        'reviewed_by', 'reviewed_at', 'updated_at',
    ])
    transaction_file.review_comments.filter(is_resolved=False, is_correction_request=True).update(
        is_resolved=True, resolved_at=now, resolved_by=actor,
    )
    AgentFileAction.record(
        transaction_file, 'resubmitted' if resubmission else 'submitted',
        actor=actor, agent=agent,
        detail=(
            f'Resubmitted after corrections: {transaction_file.address}'
            if resubmission
            else f'Submitted for review: {transaction_file.address}'
        ),
        snapshot={
            'address': transaction_file.address,
            'city': transaction_file.city,
            'postal_code': transaction_file.postal_code,
            'type': transaction_file.type,
            'mls_no': transaction_file.mls_no,
            'representation': transaction_file.representation,
            'deal_type': transaction_file.deal_type,
            'conditions_status': transaction_file.conditions_status,
            'multiple_offers': transaction_file.multiple_offers,
            'offer_date': transaction_file.offer_date.isoformat() if transaction_file.offer_date else '',
            'condition_removal_date': transaction_file.condition_removal_date.isoformat() if transaction_file.condition_removal_date else '',
            'possession_date': transaction_file.possession_date.isoformat() if transaction_file.possession_date else '',
            'list_date': transaction_file.list_date.isoformat() if transaction_file.list_date else '',
            'primary_crm_contact': transaction_file.primary_crm_contact.name if transaction_file.primary_crm_contact else '',
            'primary_crm_contact_role': transaction_file.primary_crm_contact_role,
        },
    )
    AuditLog.record(
        actor,
        'Agent file resubmitted for review' if resubmission
        else 'Agent draft submitted for review',
        'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_label} — {transaction_file.address}',
    )
    return resubmission


@require_POST
@transaction.atomic
def agent_file_submit(request, pk):
    """Move an agent's draft into the administrator review queue."""
    transaction_file, denied = _agent_draft_file(request, pk)
    if denied:
        return denied
    if (transaction_file.review_status not in {'draft', 'corrections_requested'}
            or transaction_file.status != 'pending' or transaction_file.is_completed):
        messages.error(request, 'This file has already been submitted for review.')
        return redirect('agent_file_detail', pk=transaction_file.pk)
    if _missing_review_dates(transaction_file):
        return _review_dates_redirect(transaction_file)
    _refresh_condition_status(transaction_file)
    agent = getattr(request.user, 'agent_profile', None)
    with transaction.atomic():
        _submit_agent_file(transaction_file, request.user, agent)
    messages.success(
        request,
        'File submitted for review. It is now read-only while an office administrator '
        'reviews it and assigns an official file number.',
    )
    return redirect('agent_file_detail', pk=transaction_file.pk)


@require_POST
@transaction.atomic
def agent_file_delete(request, pk):
    """Delete an unsubmitted draft, preserving its action history."""
    transaction_file, denied = _agent_draft_file(request, pk)
    if denied:
        return denied
    agent = getattr(request.user, 'agent_profile', None)
    if (transaction_file.review_status != 'draft' or transaction_file.is_completed
            or transaction_file.status != 'pending' or transaction_file.submitted_at
            or transaction_file.cancelled_offers.exists() or void_file_blocker(transaction_file)
            or transaction_file.agent_payouts.exists() or transaction_file.non_trust_receipts.exists()
            or transaction_file.trust_deposits.exists() or transaction_file.trust_balance_payments.exists()
            or transaction_file.trust_payouts.exists()):
        AgentFileAction.record(
            transaction_file, 'delete_blocked', actor=request.user, agent=agent,
            detail=(
                f'Deletion blocked after submission; review status '
                f'{transaction_file.get_review_status_display()}'
            ),
        )
        AuditLog.record(
            request.user, 'Agent draft deletion blocked', 'TransactionFile',
            transaction_file.pk,
            f'{transaction_file.file_label} — submitted files cannot be deleted by an agent',
        )
        messages.error(
            request,
            'Submitted files cannot be deleted. Ask an administrator to review the file.',
        )
        return redirect('agent_file_detail', pk=transaction_file.pk)
    file_number = transaction_file.file_label
    with transaction.atomic():
        AgentFileAction.record(
            transaction_file, 'deleted', actor=request.user, agent=agent,
            detail=f'Draft deleted: {transaction_file.address}',
        )
        AuditLog.record(
            request.user, 'Agent draft deleted', 'TransactionFile',
            transaction_file.pk,
            f'{file_number} — {transaction_file.address}',
        )
        transaction_file.delete()
    messages.success(request, 'Draft deleted.')
    return redirect('agent_files')


def _agent_owned_created_file(request, pk):
    """Own-agent created file lookup; includes own created Void files."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return None, redirect('agent_login')
    transaction_file = get_object_or_404(
        TransactionFile.objects.select_related(
            'primary_crm_contact', 'agent__user', 'created_by',
        ),
        pk=pk,
    )
    if transaction_file.created_by_id != request.user.id:
        raise Http404
    eligible = _agent_voided_drafts(request.user) if transaction_file.status == 'void' else files_for_user(request.user)
    if not eligible.filter(pk=pk).exists():
        raise Http404
    return transaction_file, None


def agent_file_void(request, pk):
    """Agent-only explicit Void action for an own draft file.

    Draft files only: submitted/finalized/posted files remain protected and are
    directed to the office workflow. The file stays stored with Void status.
    """
    transaction_file, denied = _agent_owned_created_file(request, pk)
    if denied:
        return denied
    agent = getattr(request.user, 'agent_profile', None)
    if agent is None:
        return redirect('agent_login')
    if transaction_file.status == 'void':
        messages.info(
            request,
            'This file is already Void. It remains available in your Voided Files view.',
        )
        return redirect('agent_file_detail', pk=transaction_file.pk)
    if (
        transaction_file.review_status != 'draft'
        or transaction_file.status != 'pending'
        or transaction_file.is_completed
    ):
        if request.method == 'POST':
            AgentFileAction.record(
                transaction_file, 'void_blocked', actor=request.user, agent=agent,
                detail=(
                    f'Void blocked: review status '
                    f'{transaction_file.get_review_status_display()}, transaction '
                    f'status {transaction_file.get_status_display()}. Only draft '
                    'files can be voided by an agent.'
                ),
            )
            AuditLog.record(
                request.user, 'Agent draft void blocked', 'TransactionFile',
                transaction_file.pk,
                f'{transaction_file.file_label} — only draft files can be voided by an agent',
            )
        messages.error(
            request,
            'Only draft files that have not been submitted, reviewed, finalized or '
            'completed can be voided by an agent. Submitted or finalized files remain '
            'protected for office review.',
        )
        return redirect('agent_file_detail', pk=transaction_file.pk)

    linked_contact = transaction_file.primary_crm_contact
    linked_is_customer = bool(
        linked_contact is not None
        and linked_contact.classification == 'customer'
        and linked_contact.archived_at is None
    )
    if request.method == 'POST':
        form = AgentFileVoidForm(request.POST, require_choice=linked_is_customer)
        if form.is_valid():
            try:
                result = void_agent_draft_file(
                    transaction_file, actor=request.user,
                    reason=form.cleaned_data.get('reason') or '',
                    resulting_stage=form.cleaned_data.get('resulting_stage') or '',
                )
            except (ValueError, PermissionError) as exc:
                form.add_error(None, str(exc))
            else:
                if result['already_voided']:
                    messages.info(
                        request,
                        'This file was already Void. No duplicate void action was recorded.',
                    )
                    return redirect('agent_file_detail', pk=transaction_file.pk)
                message = (
                    f'File {transaction_file.file_label} is now Void. Its data and '
                    'history remain available in Voided Files.'
                )
                if result['resulting_stage_label']:
                    message += (
                        f' Linked person record is now {result["resulting_stage_label"]}; '
                        'A–D label, notes, activities, referrals and linked files were preserved.'
                    )
                message += ' No financial or trust records were changed.'
                messages.success(request, message)
                return redirect('agent_file_detail', pk=transaction_file.pk)
    else:
        form = AgentFileVoidForm(require_choice=linked_is_customer)
    return render(request, 'transactions/agent_file_void.html', {
        'file': transaction_file,
        'form': form,
        'linked_contact': linked_contact,
        'linked_is_customer': linked_is_customer,
    })

@require_POST
def file_finalize(request, pk):
    """Admin-only: open billing once all business policies are configured."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    detail_url = f'{file.get_absolute_url()}?tab=details'
    if file.review_status != 'approved':
        messages.error(
            request,
            'Approve this agent-created file before finalizing it for billing.',
        )
        return redirect(detail_url)
    if file.status == 'active':
        messages.info(request, 'This file is already finalized; billing is open.')
        return redirect(detail_url)
    blockers = file_finalization_blockers(file)
    if blockers:
        messages.error(request, ' '.join(blockers))
        return redirect(detail_url)

    with transaction.atomic():
        file.status = 'active'
        update_fields = ['status', 'updated_at']
        if file.billing_pushed_on is None:
            file.billing_pushed_on = timezone.localdate()
            update_fields.append('billing_pushed_on')
        file.save(update_fields=update_fields)
        AuditLog.record(
            request.user, 'File finalized for billing', 'TransactionFile', file.pk,
            f'{file.file_number} finalized; billing is now open. '
            'Previous status: Pending → Finalized.',
        )
        # Calculate each represented agent's commission as part of
        # finalization. When the represented billing figures already exist this
        # also records the yearly cap charge; otherwise the profile lists the
        # file as awaiting billing instead of inventing an amount.
        breakdown, _ = refresh_file_commission(file, actor=request.user)
        cap_result = apply_file_cap_charge(file, breakdown, actor=request.user)

    message = f'File {file.file_number} is finalized. Billing is now open.'
    complete = [item for item in office_breakdowns(file) if item['complete']]
    if complete:
        for item in complete:
            message += (
                f' Commission of {item["commission"]:,.2f} CAD recorded for '
                f'{item["agent"].full_name}; final pay {item["final_pay"]:,.2f} CAD.'
            )
    else:
        message += ' Enter the represented billing figures to calculate the agent commission.'
    message += cap_result['message']
    messages.success(request, message)
    return redirect(detail_url)


@require_POST
@transaction.atomic
def file_approve(request, pk):
    """Administrator approval of an agent-submitted file.

    Approval changes only the review state. The transaction status remains
    Pending / Finalized / Sold / Void exactly as the file owner left it.
    """
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    detail_url = f'{file.get_absolute_url()}?tab=details'
    if not file.is_agent_created:
        messages.error(request, 'Only agent-created files use the review workflow.')
        return redirect(detail_url)
    if file.review_status != 'under_review':
        messages.error(request, 'Only files submitted for review can be approved.')
        return redirect(detail_url)
    agent = getattr(file.created_by, 'agent_profile', None) or file.agent
    new_number = None
    if not file.file_number:
        raw_number = (request.POST.get('file_number') or '').strip()
        if raw_number:
            try:
                new_number = validate_file_number(raw_number, exclude_pk=file.pk)
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
                return redirect(detail_url)
    with transaction.atomic():
        if new_number:
            file.file_number = new_number
        file.review_status = 'approved'
        file.reviewed_by = request.user
        file.reviewed_at = timezone.now()
        file.corrections_requested_at = None
        update_fields = [
            'review_status', 'reviewed_by', 'reviewed_at',
            'corrections_requested_at', 'updated_at',
        ]
        if new_number:
            update_fields.append('file_number')
        file.save(update_fields=update_fields)
        AgentFileAction.record(
            file, 'approved', actor=request.user, agent=agent,
            detail=(
                f'Approved; file number assigned {file.file_number}; transaction status left as {file.get_status_display()}'
                if new_number else
                f'Approved; transaction status left as {file.get_status_display()}'
            ),
        )
        AuditLog.record(
            request.user, 'Agent-created file approved', 'TransactionFile', file.pk,
            f'{file.file_label} — {file.address}; transaction status unchanged',
        )
    messages.success(
        request,
        f'File {file.file_label} approved and added to the main Files list. '
        'Its transaction status was not changed.',
    )
    return redirect(detail_url)


@require_POST
@transaction.atomic
def file_assign_number(request, pk):
    """Admin-only assignment of an official file number to an unnumbered file."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    detail_url = f'{file.get_absolute_url()}?tab=details'
    if file.file_number:
        messages.info(
            request,
            f'File number {file.file_number} is already assigned and cannot be changed.',
        )
        return redirect(detail_url)
    raw_number = (request.POST.get('file_number') or '').strip()
    if not raw_number:
        messages.error(request, 'Enter an official file number to assign.')
        return redirect(detail_url)
    try:
        number = validate_file_number(raw_number, exclude_pk=file.pk)
    except ValidationError as exc:
        messages.error(request, exc.messages[0], extra_tags='number-error')
        return redirect(detail_url)
    try:
        with transaction.atomic():
            file.file_number = number
            file.save(update_fields=['file_number', 'updated_at'])
            AuditLog.record(
                request.user, 'File number assigned', 'TransactionFile', file.pk,
                f'{number} assigned to {file.address}',
            )
    except IntegrityError:
        messages.error(request, 'That file number is already in use.', extra_tags='number-error')
        return redirect(detail_url)
    messages.success(request, f'Official file number {number} assigned.')
    return redirect(detail_url)


@require_POST
def file_reactivate(request, pk):
    """Broker/Admin: restore a Void or Cancelled file to Pending safely."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    if not user_can_reactivate_file(request.user):
        messages.error(request, 'Only an active Broker or Administrator can reactivate files.')
        return redirect('overview')
    file = get_object_or_404(TransactionFile, pk=pk)
    detail_url = f'{file.get_absolute_url()}?tab=details'
    if file.status not in {'void', 'cancelled'}:
        messages.info(
            request,
            f'File {file.file_label} is not Void or Cancelled; no reactivation action was recorded.',
        )
        return redirect(detail_url)
    if file.is_completed:
        messages.error(
            request,
            'Completed / 100% files are locked. Reopen completion with a reason before reactivating.',
        )
        return redirect(detail_url)
    previous_status = file.status
    if previous_status == 'void' and expired_listing_actions().filter(file=file).exists():
        messages.error(request, 'Choose a new listing expiry date to reopen this file.')
        return redirect(detail_url)
    previous_label = file.get_status_display()
    previous_kind = 'void' if previous_status == 'void' else 'cancellation'
    previous_reason = file.status_reason
    with transaction.atomic():
        # Conditional update keeps repeated/concurrent requests idempotent on SQLite.
        updated = TransactionFile.objects.filter(
            pk=file.pk, status=previous_status,
        ).update(
            status='pending',
            status_reason='',
            status_changed_at=timezone.now(),
            status_changed_by=request.user,
            updated_at=timezone.now(),
        )
        if updated:
            AuditLog.record(
                request.user, 'File reactivated', 'TransactionFile', file.pk,
                f'{file.file_label} — {file.address}. Previous status: '
                f'{previous_label} → Pending. Previous {previous_kind} reason: '
                f'{previous_reason or "none"}. Existing file number, agents, contacts, '
                'billing, trust, documents, comments and financial history were preserved; '
                'no financial postings were recreated.',
            )
    if updated:
        messages.success(
            request,
            f'File {file.file_label} has been reactivated with status Pending. '
            'The same record and its history were preserved.',
        )
    else:
        messages.info(request, 'This file was already reactivated. No duplicate action was recorded.')
    return redirect(detail_url)


@require_POST
def file_status_change(request, pk):
    """Broker/Admin quick status change from a shared transaction listing."""
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )

    if not request.user.is_authenticated:
        if wants_json:
            return JsonResponse(
                {'ok': False, 'error': 'Your session has expired. Sign in again.'},
                status=401,
            )
        return redirect('admin_login')
    if not is_office_user(request.user):
        message = 'Only an active Broker or Administrator can change file status.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': message}, status=403)
        messages.error(request, message)
        return redirect('admin_login')

    file = TransactionFile.objects.filter(pk=pk).first()
    if file is None:
        if wants_json:
            return JsonResponse(
                {'ok': False, 'error': 'That file could not be found.'}, status=404,
            )
        raise Http404
    form = QuickStatusForm(request.POST)
    if not form.is_valid():
        message = 'Select an authorized status: Finalized, Pending or Sold.'
        errors = form.errors.get('status')
        if errors:
            message = errors[0]
        if wants_json:
            return JsonResponse({'ok': False, 'error': message}, status=400)
        messages.error(request, message)
        return redirect(f'{file.get_absolute_url()}?tab=details')
    try:
        result = change_file_status(
            file, form.cleaned_data['status'], actor=request.user,
        )
    except ValueError as exc:
        message = str(exc)
        if wants_json:
            return JsonResponse({'ok': False, 'error': message}, status=400)
        messages.error(request, message)
        return redirect(f'{file.get_absolute_url()}?tab=details')

    label = file.get_status_display()
    message = (
        f'Status for {file.address} changed to {label}.'
        if result['changed'] else f'{file.address} is already {label}.'
    )
    if wants_json:
        badge_html = render_to_string(
            'components/status_badge.html', {'file': file, 'status': file.status}, request=request,
        )
        return JsonResponse({
            'ok': True,
            'changed': result['changed'],
            'file_id': file.pk,
            'status': file.status,
            'status_label': label,
            'status_badge_html': badge_html,
            'message': message,
            'can_finalize': (
                file.status == 'pending'
                and file.review_status == 'approved'
                and not file.is_completed
            ),
        })
    messages.success(request, message)
    return redirect(f'{file.get_absolute_url()}?tab=details')

@require_POST
def file_internal_comment_post(request, pk):
    """Admin-only internal office conversation message for one transaction."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    body = (
        request.POST.get('body')
        or request.POST.get('comment')
        or request.POST.get('message')
        or ''
    ).strip()
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )
    if not body:
        if wants_json:
            return JsonResponse({'error': 'Write a comment before posting.'}, status=400)
        messages.error(request, 'Write a comment before posting.')
        return redirect(f'{file.get_absolute_url()}?tab=details#internal-notes')
    priority = request.POST.get('priority', 'general')
    if priority not in dict(FileInternalComment.PRIORITIES):
        return JsonResponse({'error': 'Choose a valid comment priority.'}, status=400)
    comment = FileInternalComment.objects.create(
        file=file,
        priority=priority,
        author=request.user,
        author_name=(
            request.user.get_full_name()
            or request.user.username
            or request.user.email
            or 'Office user'
        )[:150],
        body=body,
    )
    AuditLog.record(
        request.user, 'Internal file comment added', 'TransactionFile', file.pk,
        f'{file.file_label}: internal office conversation comment added.',
    )
    if wants_json:
        html = render_to_string(
            'transactions/partials/internal_comment.html',
            {'comment': comment, 'file': file},
            request=request,
        )
        return JsonResponse({
            'ok': True,
            'html': html,
            'comment': {
                'id': comment.pk,
                'author': comment.author_label,
                'body': comment.body,
                'created_at': timezone.localtime(comment.created_at).isoformat(),
            },
        })
    messages.success(request, 'Comment posted to internal notes.')
    return redirect(f'{file.get_absolute_url()}?tab=details#internal-notes')


def file_internal_comments_print(request, pk):
    """Admin-only printable full internal conversation history."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related('agent__user'), pk=pk,
    )
    comments = list(file.internal_comments.select_related('author').all())
    return render(request, 'transactions/internal_comments_print.html', {
        'file': file,
        'comments': comments,
        'printed_at': timezone.localtime(),
    })


def _admin_agent_file(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return None, redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related(
            'created_by', 'agent', 'primary_crm_contact',
        ),
        pk=pk,
    )
    if not file.is_agent_created:
        messages.error(request, 'Only agent-created files use the review workflow.')
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    return file, None


def _file_review_redirect(file):
    return redirect(f'{file.get_absolute_url()}?tab=details')


def _conversation_file(user, pk):
    if is_office_user(user):
        return get_object_or_404(TransactionFile, pk=pk)
    if user.is_authenticated and user.role == 'agent':
        return get_object_or_404(files_for_user(user), pk=pk)
    raise PermissionDenied


@require_POST
@transaction.atomic
def file_message_delete(request, pk, kind, comment_pk):
    file = _conversation_file(request.user, pk)
    if kind == 'internal' and is_office_user(request.user):
        rows = file.internal_comments
        anchor = 'internal-notes'
        label = 'Internal note'
    elif kind == 'chat' and file.status not in {'void', 'cancelled'}:
        # A correction request is a review / payout control, not an ordinary message.
        rows = file.review_comments.filter(Q(is_correction_request=False) | Q(is_resolved=True))
        anchor = 'review-conversation'
        label = 'Agent chat message'
    else:
        raise Http404
    comment = get_object_or_404(rows.select_for_update(), pk=comment_pk, author=request.user)
    if kind == 'chat':
        comment.unread_by.clear()
    comment.deleted_at = timezone.now()
    comment.save(update_fields=['deleted_at'])
    AuditLog.record(request.user, f'{label} deleted', type(comment).__name__, comment.pk,
                    f'{file.file_number}: removed by author.')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'ok': True})
    messages.success(request, f'{label} deleted.')
    route = 'agent_file_detail' if request.user.role == 'agent' else 'file_detail'
    return redirect(f'{reverse(route, args=[file.pk])}?tab=details#{anchor}')


def _review_history(request, file):
    return render_to_string('transactions/partials/review_messages.html', {
        'file': file, 'request': request, 'csrf_token': get_token(request),
        'read_only': request.user.role == 'agent',
        'review_comments': file.review_comments.select_related('author__agent_profile', 'resolved_by'),
    })


def _agent_payment_update(user, file):
    """Share the agent-safe banner between the initial view and live updates."""
    if file.status not in {'active', 'sold'}:
        return None
    agent = user.agent_profile
    paid = latest_agent_payment(file, agent)
    if paid:
        progress = agent_payout_progress_summary(file, agent=agent)
        if progress['posted_cents'] > 0:
            return {
                'stage': 'paid' if progress['fully_paid'] else 'partial',
                'headline': ('Congratulations! Payout recorded · Paid' if progress['fully_paid']
                             else 'Payout recorded · Partial payment'),
                'detail': (f"{format_cad_cents(progress['posted_cents'])} · "
                           f"{paid.get_payment_method_display()} · {_format_filter_date(paid.payout_date)}"),
            }
    workflow_kind = transaction_workflow(file)
    if resale_settlement(file) or workflow_kind in {WORKFLOW_BUYER_RESALE, WORKFLOW_BUYER_NEW_HOME}:
        from transactions.services import commission_received_status
        receipt_status = commission_received_status(file)
        commission_received = bool(receipt_status['received'])
        commission_partial = bool(receipt_status['partial'])
    else:
        commission_received = any(
            payout.date_paid and (payout.amount_cents or 0) != 0
            and not payout.has_reversal
            for payout in file.trust_payouts.filter(
                payment_type='brokerage_account',
            )
        )
        commission_partial = False
    if resale_settlement(file) and receipt_status.get('issue'):
        return {
            'stage': 'awaiting', 'headline': 'Payout pending — check Docket',
            'detail': receipt_status['issue'].body,
        }
    if commission_received:
        expected_detail = 'Expected to be paid soon.'
        if resale_settlement(file):
            expected_detail = f"Expected payout by {receipt_status['due_date']:%b %d, %Y}."
        ready_preview = payout_push_preview(file)
        if (ready_preview['can_push'] and not ready_preview['existing_payouts']
                and payout_approval_state(file, preview=ready_preview)['approved']):
            expected_detail = 'Ready to pay. Awaiting payment confirmation.'
        if file.payout_date:
            expected_detail += f" Expected payout date: {_format_filter_date(file.payout_date)}."
        return {
            'stage': 'received',
            'headline': 'Brokerage has received your commission',
            'detail': expected_detail,
        }
    if file.is_completed:
        return None
    if resale_settlement(file) and current_lawyer_receipts().filter(file=file).exists():
        return {
            'stage': 'awaiting', 'headline': 'Money received from the lawyer',
            'detail': ('Waiting for the other brokerage to clear its payment.'
                       if file.representation == 'seller' and receipt_status['waiting_outside']
                       else 'Waiting for clearance.'),
        }
    if commission_partial:
        return {
            'stage': 'awaiting',
            'headline': 'Part of your commission has been received',
            'detail': 'The remaining commission has not been received yet. Your payout follows once it is fully received.',
        }
    return {
        'stage': 'awaiting',
        'headline': 'Commission not yet received by the brokerage',
        'detail': 'The office will update this status when the commission is actually received.',
    }


@never_cache
@require_GET
def file_message_updates(request):
    """Refresh only the bell and changed histories, never the user's open forms."""
    user = request.user
    if not user.is_authenticated or request.GET.get('viewer', str(user.pk)) != str(user.pk):
        raise PermissionDenied
    data = {}
    if 'file' in request.GET:
        pk = request.GET['file']
        if not (pk.isascii() and pk.isdecimal() and len(pk) <= 18):
            raise Http404
        file = _conversation_file(user, pk)
        if user.role == 'agent' and 'payment' in request.GET:
            update = _agent_payment_update(user, file)
            data['payment'] = render_to_string(
                'transactions/partials/agent_payment_update.html', {'agent_payment_update': update},
            )
            data['payment_badge'] = render_to_string('components/status_badge.html', {
                'file': file, 'status': file.status, 'agent_payment_update': update,
            })
        if 'messages' in request.GET:
            counts = file.review_comments.aggregate(
                total=Count('pk'), last=Max('pk'), addressed=Count('pk', filter=Q(is_resolved=True)),
            )
            if (request.GET['messages'] != str(counts['total'])
                    or request.GET.get('addressed') != str(counts['addressed'])
                    or ('last_message' in request.GET and request.GET['last_message'] != str(counts['last'] or ''))):
                data['messages'] = _review_history(request, file)
        if is_office_user(user) and 'notes' in request.GET:
            counts = file.internal_comments.aggregate(total=Count('pk'), last=Max('pk'))
            if (request.GET['notes'] != str(counts['total'])
                    or ('last_note' in request.GET and request.GET['last_note'] != str(counts['last'] or ''))):
                data['notes'] = render_to_string('transactions/partials/internal_comments.html', {
                    'file': file, 'request': request, 'csrf_token': get_token(request),
                    'internal_comments': file.internal_comments.select_related('author'),
                    'legacy_internal_note': file.comments,
                })

    alerts = list(unread_file_messages(user))
    data['alerts'] = render_to_string('transactions/partials/message_alerts.html', {
        'unread_file_messages': alerts, 'is_agent_user': user.role == 'agent',
    })
    data['notices'] = render_to_string('transactions/partials/file_notices.html', {
        'items': file_notices(user),
    })
    return JsonResponse(data)


@require_POST
def file_notice_read(request):
    from transactions.models import FileNoticeRead
    if not request.user.is_authenticated:
        raise PermissionDenied
    if request.POST.get('viewer', str(request.user.pk)) != str(request.user.pk):
        raise PermissionDenied
    key = request.POST.get('notice')
    if not any(row['notice'] == key for row in file_notices(request.user)):
        raise Http404
    FileNoticeRead.objects.get_or_create(user=request.user, notice=key)
    return JsonResponse({'read': True})


@require_POST
def file_messages_read(request, pk):
    """Acknowledge only this recipient's messages through the last one displayed."""
    file = _conversation_file(request.user, pk)
    if request.POST.get('viewer', str(request.user.pk)) != str(request.user.pk):
        raise PermissionDenied
    through = request.POST.get('through', '')
    if not (through.isascii() and through.isdecimal() and len(through) <= 18):
        return JsonResponse({'error': 'Choose a message on this file.'}, status=400)
    last = get_object_or_404(file.review_comments, pk=through)
    unread = request.user.unread_file_messages
    selection = unread.filter(file=file, pk__lte=last.pk)
    if request.POST.get('single'):
        selection = selection.filter(pk=last.pk)
    ids = list(selection.values_list('pk', flat=True))
    if ids:
        unread.remove(*ids)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'read': ids})
    route = 'agent_file_detail' if request.user.role == 'agent' else 'file_detail'
    return redirect(reverse(route, args=[file.pk]) + '?tab=details#review-conversation')


@require_POST
def file_request_corrections(request, pk):
    """Admin requests corrections; the agent can edit and resubmit."""
    file, denied = _admin_agent_file(request, pk)
    if denied:
        return denied
    if file.status in {'void', 'cancelled'} or file.review_status != 'under_review':
        messages.error(request, 'Only a file under review can be returned for corrections.')
        return _file_review_redirect(file)
    body = (request.POST.get('comment') or '').strip()
    if not body:
        messages.error(request, 'Enter the corrections needed before returning the file.')
        return _file_review_redirect(file)
    agent = getattr(file.created_by, 'agent_profile', None) or file.agent
    with transaction.atomic():
        comment = FileReviewComment.objects.create(
            file=file, author=request.user, body=body, is_correction_request=True,
        )
        notify_file_message(comment, request)
        file.review_status = 'corrections_requested'
        file.corrections_requested_at = timezone.now()
        file.reviewed_by = request.user
        file.reviewed_at = timezone.now()
        file.save(update_fields=[
            'review_status', 'corrections_requested_at', 'reviewed_by',
            'reviewed_at', 'updated_at',
        ])
        AgentFileAction.record(
            file, 'corrections_requested', actor=request.user, agent=agent,
            detail='Office requested corrections; file returned to the agent for editing.',
        )
        AuditLog.record(
            request.user, 'Agent-created file corrections requested',
            'TransactionFile', file.pk,
            f'{file.file_number} returned to the agent for corrections.',
        )
    messages.success(
        request,
        f'Corrections requested for {file.file_number}. The agent can edit and resubmit it.',
    )
    return _file_review_redirect(file)


@require_POST
def file_review_comment(request, pk):
    """Admin posts a review-conversation message, optionally requesting corrections."""
    if not is_office_user(request.user):
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('created_by'), pk=pk)
    if file.status in {'void', 'cancelled'}:
        messages.error(request, 'Review messages are not available on void or cancelled files.')
        return _file_review_redirect(file)
    body = (request.POST.get('comment') or '').strip()
    if not body:
        messages.error(request, 'Enter a comment before saving.')
        return _file_review_redirect(file)
    want_corrections = request.POST.get('request_corrections') in {'1', 'on', 'true'}
    if want_corrections and (not file.is_agent_created or file.review_status != 'under_review'):
        messages.error(request, 'Only a file under review can be returned for corrections.')
        return _file_review_redirect(file)
    agent = getattr(file.created_by, 'agent_profile', None) or file.agent
    now = timezone.now()
    with transaction.atomic():
        comment = FileReviewComment.objects.create(
            file=file, author=request.user, body=body,
            is_correction_request=want_corrections,
        )
        notify_file_message(comment, request)
        if want_corrections:
            file.review_status = 'corrections_requested'
            file.corrections_requested_at = now
            file.reviewed_by = request.user
            file.reviewed_at = now
            file.save(update_fields=[
                'review_status', 'corrections_requested_at', 'reviewed_by',
                'reviewed_at', 'updated_at',
            ])
            AgentFileAction.record(
                file, 'corrections_requested', actor=request.user, agent=agent,
                detail='Office requested corrections; file returned to the agent for editing.',
            )
            AuditLog.record(
                request.user, 'Agent-created file corrections requested',
                'TransactionFile', file.pk,
                f'{file.file_number} returned to the agent for corrections.',
            )
            messages.success(
                request,
                f'Corrections requested for {file.file_number}. The agent can edit and resubmit it.',
            )
        else:
            AgentFileAction.record(
                file, 'comment_added', actor=request.user, agent=agent,
                detail='Office review message added to conversation.',
            )
            AuditLog.record(
                request.user, 'Agent-created file office comment added' if file.is_agent_created
                else 'Office file message added',
                'TransactionFile', file.pk,
                f'{file.file_number} office review comment added.',
            )
    if not want_corrections:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'messages': _review_history(request, file)})
        messages.success(request, 'Review message added to the file conversation.')
    return _file_review_redirect(file)


@require_POST
@transaction.atomic
def flag_payout_issue(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    if (not resale_settlement(file) or file.status != 'active' or file.review_status != 'approved'
            or file.agent_payouts.exists() or pending_payout_issue(file)):
        messages.error(request, 'Cannot flag another issue on this file.')
        return _file_review_redirect(file)
    body = request.POST.get('comment', '').strip()
    if not body:
        messages.error(request, 'Describe the issue for the assigned agent.')
        return redirect(f'{file.get_absolute_url()}?tab=billing#payout-closing')
    comment = FileReviewComment.objects.create(
        file=file, author=request.user, body=body, is_correction_request=True,
    )
    AuditLog.record(request.user, 'Agent payout held for file review', 'FileReviewComment',
                    comment.pk, file.file_number)
    messages.success(request, 'Payout held. The assigned agent can see the issue.')
    return redirect(f'{file.get_absolute_url()}?tab=details#review-conversation')


@require_POST
def file_review_comment_resolve(request, pk, comment_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    comment = get_object_or_404(FileReviewComment, pk=comment_pk, file=file)
    if not comment.is_resolved:
        comment.is_resolved = True
        comment.resolved_at = timezone.now()
        comment.resolved_by = request.user
        comment.save(update_fields=['is_resolved', 'resolved_at', 'resolved_by'])
        AuditLog.record(
            request.user, 'Review comment marked addressed', 'FileReviewComment', comment.pk,
            f'{file.file_number}: review conversation message marked addressed.',
        )
        messages.success(request, 'Review comment marked as addressed.')
    return _file_review_redirect(file)


@require_POST
def file_review_reply(request, pk):
    """Authorized assigned agent replies in the file's review conversation."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    file = get_object_or_404(files_for_user(request.user), pk=pk)
    if file.status in {'void', 'cancelled'}:
        messages.error(request, 'Review replies are not available on void or cancelled files.')
        return redirect('agent_file_detail', pk=file.pk)
    body = (request.POST.get('comment') or '').strip()
    if not body:
        messages.error(request, 'Enter a reply before sending.')
        return redirect('agent_file_detail', pk=file.pk)
    agent = getattr(request.user, 'agent_profile', None)
    with transaction.atomic():
        comment = FileReviewComment.objects.create(
            file=file, author=request.user, body=body, is_correction_request=False,
        )
        notify_file_message(comment, request)
        AgentFileAction.record(
            file, 'comment_added', actor=request.user, agent=agent,
            detail='Agent reply added to the file review conversation.',
        )
        AuditLog.record(
            request.user, 'Agent file review reply added', 'TransactionFile', file.pk,
            f'{file.file_number} review conversation reply added by assigned agent.',
        )
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'messages': _review_history(request, file)})
    messages.success(request, 'Reply added to Agent chat.')
    return redirect('agent_file_detail', pk=file.pk)


@transaction.atomic
def file_review_finalize(request, pk):
    """One office-controlled atomic review approval + Finalize for Billing."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related('created_by', 'agent').prefetch_related(
            'review_comments__author', 'agent_assignments__agent',
        ),
        pk=pk,
    )
    if not file.is_agent_created:
        messages.error(request, 'Only agent-created submitted files use this combined action.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.review_status == 'approved' and file.status == 'active':
        messages.info(request, 'This file is already approved and finalized for billing.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.review_status != 'under_review' or file.status != 'pending' or file.is_completed:
        messages.error(request, 'Only a submitted Need Review file in Pending status can be finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if request.POST.get('review_key', file.office_notice_key) != file.office_notice_key:
        messages.error(request, 'The agent submitted a new version. Review the latest details before approving.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    form = ReviewFinalizeForm(request.POST or None, instance=file)
    if request.method == 'POST' and form.is_valid():
        candidate = form.save(commit=False)
        try:
            result = approve_and_finalize_file(
                candidate, actor=request.user,
                office_data={
                    'file_number': candidate.file_number,
                    'sale_price_cents': candidate.sale_price_cents,
                    'expected_agent_payout_cents': candidate.expected_agent_payout_cents,
                    'review_estimate_percent': candidate.review_estimate_percent,
                    'multiple_offers': candidate.multiple_offers,
                    'pending_date': candidate.pending_date,
                    'close_date': candidate.close_date,
                    'payout_date': candidate.payout_date,
                    'comments': candidate.comments,
                    'commission_note': candidate.commission_note,
                    'deal_type': candidate.deal_type,
                },
            )
        except (ValueError, PermissionError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(
                request,
                f'File {file.file_number} approved and finalized for billing. '
                'Review and billing states were recorded separately; no cap, trust or payment was posted.',
            )
            return redirect(f'{file.get_absolute_url()}?tab=billing')
    if request.method == 'POST':
        messages.error(request, 'Please correct the office review fields below before finalizing.')
    context = _detail_context(request, file, False)
    context.update({
        'tab': 'details',
        'review_finalize_form': form,
        'review_finalize_mode': True,
    })
    return render(request, 'transactions/file_detail.html', context)


@require_POST
def file_complete(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    try:
        complete_file(file, actor=request.user)
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'File {file.file_number} is marked Completed / 100%.')
    return redirect(f'{file.get_absolute_url()}?tab=details')


@require_POST
def file_reopen_completion(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    try:
        reopen_file_completion(
            file, actor=request.user, reason=request.POST.get('reason') or '',
            target_status=(request.POST.get('target_status') or '').strip() or None,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'Completion reopened for {file.file_number}. The reason was recorded in the audit log.',
        )
    return redirect(f'{file.get_absolute_url()}?tab=details')


def _condition_file_access(request, pk):
    """Admins can manage conditions; creator agents can edit own draft/corrections."""
    if not request.user.is_authenticated:
        return None, redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status in {'void', 'cancelled'} or file.is_completed:
        messages.error(
            request,
            'Conditions cannot be changed on a void, cancelled or completed file.',
        )
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    if request.user.role == 'admin':
        return file, None
    if request.user.role == 'agent' and (
        file.created_by_id == request.user.id
        and file.status == 'pending'
        and file.review_status in {'draft', 'corrections_requested'}
        and files_for_user(request.user).filter(pk=file.pk).exists()
    ):
        return file, None
    messages.error(request, 'You do not have permission to change this file’s conditions.')
    return None, redirect(f'{file.get_absolute_url()}?tab=details')


def _condition_redirect(request, file):
    if request.user.role == 'agent':
        return redirect('agent_file_detail', pk=file.pk)
    return redirect(f'{file.get_absolute_url()}?tab=details')


def _renewal_event(file, user):
    if file.status != 'void' or not user.is_authenticated:
        return None
    if not user_can_reactivate_file(user) and not (
        user.role == 'agent' and file.created_by_id == user.pk and file_accessible_by(file, user)
    ):
        return None
    return expired_listing_actions().filter(file=file).values_list('pk', flat=True).first()


def _renew_expired_listing(request, pk):
    file = get_object_or_404(TransactionFile.objects.select_for_update(), pk=pk)
    event = _renewal_event(file, request.user)
    if not event or request.POST.get('expiry_event') != str(event):
        raise PermissionDenied
    form = ListingRenewalForm(request.POST)
    if not form.is_valid():
        context = _detail_context(request, file, request.user.role == 'agent')
        context['renewal_form'] = form
        return render(request, 'transactions/file_detail.html', context)
    new_expiry = form.cleaned_data['listing_expiry']
    now = timezone.now()
    changed = TransactionFile.objects.filter(
        pk=file.pk, status='void', status_changed_at=file.status_changed_at,
    ).update(
        status='pending', listing_expiry=new_expiry, status_reason='',
        status_changed_at=now, status_changed_by=request.user, updated_at=now,
    )
    if changed:
        detail = f'Listing reopened. Expiry changed from {file.listing_expiry} to {new_expiry}.'
        AgentFileAction.record(file, 'renewed', actor=request.user, detail=detail)
        AuditLog.record(request.user, 'Expired listing reopened', 'TransactionFile', pk, detail)
        messages.success(request, 'Listing extended and reopened.')
    return _condition_redirect(request, file)


@require_POST
@transaction.atomic
def listing_update(request, pk):
    if request.POST.get('action') == 'renew':
        return _renew_expired_listing(request, pk)
    file, denied = _condition_file_access(request, pk)
    if denied:
        return denied
    if not may_manage_listing(file, request.user):
        raise PermissionDenied
    action = request.POST.get('action')
    if request.POST.get('number') != str(file.offer_number):
        messages.error(request, 'This offer changed. Review the current listing and try again.')
        return _condition_redirect(request, file)
    result = ''
    invalid = {}
    if action == 'listing':
        form = ListingForm(request.POST)
        if form.is_valid() and file.offer_date and form.cleaned_data['listing_expiry'] and (
                form.cleaned_data['listing_expiry'] < file.offer_date):
            form.add_error('listing_expiry', 'Expiry cannot be before the current offer date.')
        if form.is_valid():
            file.list_date = form.cleaned_data['list_date']
            file.list_price_cents = to_cents(form.cleaned_data['list_price'])
            file.listing_expiry = form.cleaned_data['listing_expiry']
            file.listing_withdrawn = False
            file.save(update_fields=['list_date', 'list_price_cents', 'listing_expiry', 'listing_withdrawn', 'updated_at'])
            result = 'Listing updated.'
        else:
            invalid['listing_form'] = form
    elif action == 'withdraw' and not file.offer_date and not void_file_blocker(file):
        file.listing_withdrawn = True
        file.save(update_fields=['listing_withdrawn', 'updated_at'])
        result = 'Listing withdrawn.'
    elif action == 'offer':
        form = ListingOfferForm(request.POST)
        conditions, provided = _make_condition_formset(request, file)
        valid = form.is_valid()
        if file.listing_status in ('Expired', 'Withdrawn') or previous_offer_unsettled(file):
            form.add_error(None, 'Reactivate the listing and finish the previous offer first.')
        if not file.list_price_cents or not file.list_date:
            form.add_error(None, 'Enter the list price and listing date first.')
        if file.listing_expiry and form.cleaned_data.get('offer_date') and form.cleaned_data['offer_date'] > file.listing_expiry:
            form.add_error('offer_date', 'Extend the listing through the offer date first.')
        if (not provided or conditions.is_valid()) and valid and not form.errors:
            file.sale_price_cents = to_cents(form.cleaned_data['sale_price'])
            for name in ('offer_date', 'possession_date', 'multiple_offers'):
                setattr(file, name, form.cleaned_data[name])
            file.save(update_fields=['offer_date', 'sale_price_cents', 'possession_date', 'multiple_offers', 'updated_at'])
            set_acceptance_date(file, form.cleaned_data['acceptance_date'], actor=request.user)
            if provided:
                _sync_condition_formset(conditions, file, request.user)
            _refresh_condition_status(file)
            result = 'Accepted offer saved.'
        else:
            invalid.update(offer_form=form, offer_conditions=conditions)
    elif action in ('cancel', 'failed') and file.offer_date:
        reason = 'Offer cancelled'
        if action == 'failed':
            condition = get_object_or_404(file.conditions, pk=request.POST.get('condition'))
            reason = f'Condition not satisfied — {condition.display_name}'
        archive_listing_offer(file, request.user, reason)
        result = 'Offer cancelled. The listing and its history are saved.'
    elif action == 'reference' and request.user.role == 'admin':
        ref = request.POST.get('reference', '').strip().upper()
        if not ref or len(ref) > 30:
            messages.error(request, 'Enter a trade number up to 30 characters.')
            return _condition_redirect(request, file)
        number = request.POST.get('trade', str(file.offer_number))
        if not number.isdecimal() or len(number) > 9:
            raise Http404
        number = int(number)
        references = {old.number: old.label for old in file.cancelled_offers.all()}
        references[file.offer_number] = file.trade_reference or file.trade_label(file.offer_number)
        if any(label.upper() == ref for n, label in references.items() if n != number):
            messages.error(request, 'This listing already has a trade with that number.')
            return _condition_redirect(request, file)
        if file.offer_number == number:
            file.trade_reference = ref
            file.save(update_fields=['trade_reference', 'updated_at'])
        else:
            old = get_object_or_404(file.cancelled_offers, number=number)
            old.trade_reference = ref
            old.save(update_fields=['trade_reference'])
        AuditLog.record(request.user, 'Trade reference updated', 'TransactionFile', file.pk,
                        f'Offer {number}: {references[number]} to {ref}')
        messages.success(request, 'Trade number saved.')
        return redirect(f'{file.get_absolute_url()}?tab=trust')
    else:
        messages.error(request, 'That action is unavailable for this listing.')
        return _condition_redirect(request, file)
    if invalid:
        context = _detail_context(request, file, request.user.role == 'agent')
        context.update(invalid, listing_dialog=action)
        return render(request, 'transactions/file_detail.html', context)
    AuditLog.record(request.user, result, 'TransactionFile', file.pk, file.file_label)
    if _expire_saved_listing(file):
        return _condition_redirect(request, file)
    messages.success(request, result)
    if request.user.role == 'admin' and request.POST.get('from') == 'trust':
        return redirect(f'{file.get_absolute_url()}?tab=trust')
    return _condition_redirect(request, file)


@require_POST
@transaction.atomic
def file_condition_add(request, pk):
    file, denied = _condition_file_access(request, pk)
    if denied:
        return denied
    form = FileConditionForm(request.POST)
    if form.is_valid():
        condition = form.save(commit=False)
        condition.file = file
        condition.created_by = request.user
        if condition.actual_removal_date:
            condition.actual_removed_by = request.user
            condition.actual_removed_at = timezone.now()
        condition.save()
        _refresh_condition_status(file)
        AuditLog.record(
            request.user, 'File condition added', 'FileCondition', condition.pk,
            f'{file.file_number}: {condition.display_name} due {condition.deadline}.',
        )
        messages.success(request, f'Condition “{condition.display_name}” added.')
    else:
        messages.error(request, 'Enter a valid condition type, deadline and custom name for Other.')
    return _condition_redirect(request, file)


@require_POST
@transaction.atomic
def file_condition_delete(request, pk, condition_pk):
    file, denied = _condition_file_access(request, pk)
    if denied:
        return denied
    condition = get_object_or_404(FileCondition, pk=condition_pk, file=file)
    label = condition.display_name
    deadline = condition.deadline
    condition.delete()
    _refresh_condition_status(file)
    AuditLog.record(
        request.user, 'File condition removed', 'TransactionFile', file.pk,
        f'{file.file_number}: removed condition {label} due {deadline}.',
    )
    messages.success(request, f'Condition “{label}” removed.')
    return _condition_redirect(request, file)


@require_POST
@transaction.atomic
def file_condition_update(request, pk, condition_pk):
    """Update a saved condition (including deadline) without duplicating it."""
    file, denied = _condition_file_access(request, pk)
    if denied:
        return denied
    condition = get_object_or_404(FileCondition, pk=condition_pk, file=file)
    data = request.POST.copy()
    for field_name in ('condition_type', 'custom_label', 'deadline', 'extended_to', 'actual_removal_date', 'notes'):
        if field_name not in data:
            current = getattr(condition, field_name)
            data[field_name] = current.isoformat() if hasattr(current, 'isoformat') else (current or '')
    previous_removed = condition.actual_removal_date
    form = FileConditionForm(data, instance=condition)
    if form.is_valid():
        updated = form.save(commit=False)
        updated.file = file
        if updated.actual_removal_date and updated.actual_removal_date != previous_removed:
            updated.actual_removed_by = request.user
            updated.actual_removed_at = timezone.now()
        elif not updated.actual_removal_date:
            updated.actual_removed_by = None
            updated.actual_removed_at = None
        updated.save()
        _refresh_condition_status(file)
        AuditLog.record(
            request.user, 'File condition updated', 'FileCondition', updated.pk,
            f'{file.file_label}: {updated.display_name} due {updated.deadline}, extension {updated.extended_to}.',
        )
        messages.success(request, f'Condition “{updated.display_name}” updated.')
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return _condition_redirect(request, file)


@require_POST
def file_allocation_save(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    agent_id = request.POST.get('agent') or ''
    agent = None
    from agents.models import AgentProfile
    if str(agent_id).isdigit():
        agent = AgentProfile.objects.filter(pk=agent_id).first()
    side = (request.POST.get('side') or '').strip()
    allocation_type = (request.POST.get('allocation_type') or 'percentage').strip()
    raw_percentage = (request.POST.get('percentage') or '').strip()
    raw_fixed = (request.POST.get('fixed_amount') or '').strip()
    percentage = None
    fixed_cents = None
    try:
        if raw_percentage:
            from decimal import Decimal as _D
            percentage = _D(raw_percentage)
        if raw_fixed:
            from decimal import Decimal as _D
            fixed_cents = to_cents(_D(raw_fixed))
    except Exception:
        messages.error(request, 'Enter valid allocation numbers.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    try:
        if agent is None:
            raise ValueError('Choose an assigned agent.')
        save_agent_allocation(
            file, agent=agent, side=side, allocation_type=allocation_type,
            percentage=percentage, fixed_amount_cents=fixed_cents,
            notes=request.POST.get('notes') or '', actor=request.user,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            'Proposed agent allocation saved and audited. Final posting rule still requires brokerage confirmation.',
        )
    return redirect(f'{file.get_absolute_url()}?tab=details')


def _broker_payment_files(user):
    if not is_broker(user):
        raise PermissionDenied
    files = TransactionFile.objects.all()
    profile = getattr(user, 'member_profile', None)
    if profile and profile.access_level == 'office':
        return files.filter(office__in=profile.offices.all())
    if profile and profile.access_level == 'region':
        return files.filter(office__region__in=profile.regions.all())
    return files


def _payload_ready(file, preview, approval):
    return (
        approval['approved'] and not file.is_completed
        and preview['can_push'] and not preview['existing_payouts']
        and all(row['net_payout_cents'] >= 0 for row in preview['rows'])
        and any(row['net_payout_cents'] > 0 for row in preview['rows'])
    )


def _payload_items(user):
    return PayloadItem.objects.filter(file__in=_broker_payment_files(user)).select_related(
        'file',
    ).prefetch_related('file__agent_payouts__agent__user').order_by('-queued_at', '-pk')


def _payload_preview(item, actor=None):
    preview = payout_push_preview(item.file, actor=actor)
    approval = payout_approval_state(item.file, preview=preview)
    if item.fingerprint == approval['fingerprint'] and _payload_ready(item.file, preview, approval):
        return preview


@require_GET
def payload_queue(request):
    queue = _payload_items(request.user)
    filters = PayloadFilterForm(request.GET)
    items = []
    if filters.is_valid():
        data = filters.cleaned_data
        if data['date_from']:
            queue = queue.filter(queued_at__date__gte=data['date_from'])
        if data['date_to']:
            queue = queue.filter(queued_at__date__lte=data['date_to'])
        query = data['q'].casefold()
        for item in queue:
            item.payouts = [p for p in item.file.agent_payouts.all() if p.kind == 'payout']
            if data['status'] and bool(item.payouts) != (data['status'] == 'paid'):
                continue
            names = ([p.agent.full_name for p in item.payouts] if item.payouts
                     else [row['agent_name'] for row in item.rows])
            if query and not any(query in value.casefold() for value in (
                item.file.file_number, item.file.address, *names,
            )):
                continue
            item.ready = not item.payouts and bool(_payload_preview(item))
            items.append(item)
    return render(request, 'transactions/payload.html', {'items': items, 'filters': filters})


@require_POST
def payload_send(request):
    queue = _payload_items(request.user)
    ids = request.POST.getlist('files')
    if not ids or any(not value.isdecimal() or len(value) > 18 for value in ids):
        messages.error(request, 'Select at least one pending file.')
        return redirect('payload_queue')
    confirming = request.POST.get('action') == 'complete'
    try:
        with transaction.atomic():
            items = list(queue.select_for_update().filter(file_id__in=ids))
            if len(items) != len(ids):
                raise Http404
            for item in items:
                preview = _payload_preview(item, actor=request.user)
                if not preview:
                    raise ValueError(f'{item.file.file_number} is no longer pending or needs review in Billing.')
                item.form = PayoutPushForm(
                    request.POST if confirming else None, prefix=f'file-{item.file_id}',
                    initial={'preview_token': preview['preview_token']},
                )
            if confirming and all(item.form.is_valid() for item in items):
                for item in items:
                    result = _record_payout(item.file, request.user, item.form, from_payload=True)
                    if result['already_posted']:
                        raise ValueError(f'{item.file.file_number} was already paid.')
                messages.success(request, f'Manual payouts recorded for {len(items)} file(s). No money was sent.')
                return redirect('payload_queue')
    except (ValueError, PermissionError) as exc:
        messages.error(request, f'{exc} No new payouts recorded. Review your selection again.')
        return redirect('payload_queue')
    return render(request, 'transactions/payload_review.html', {'items': items})


def _record_payout(file, actor, form, *, from_payload):
    data = form.cleaned_data
    result = push_file_payout(
        file, actor=actor, payout_date=data['payout_date'], payment_method=data['payment_method'],
        reference=data['reference'], notes=data['notes'], confirmed=data['confirm'],
        preview_token=data['preview_token'],
    )
    if from_payload and not result['already_posted']:
        AuditLog.record(actor, 'Payload completed', 'TransactionFile', file.pk,
                        f'{file.file_number} — manual payout recorded.')
    return result


@require_POST
@transaction.atomic
def queue_payload(request, pk):
    file = get_object_or_404(_broker_payment_files(request.user).select_for_update(), pk=pk)
    preview = payout_push_preview(file)
    approval = payout_approval_state(file, preview=preview)
    if (not _payload_ready(file, preview, approval)
            or request.POST.get('fingerprint') != approval['fingerprint']):
        messages.error(request, 'Check the current Broker Review and payout requirements before queuing.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    if not PayloadItem.objects.filter(file=file, fingerprint=approval['fingerprint']).exists():
        item, _ = PayloadItem.objects.update_or_create(file=file, defaults={
            'fingerprint': approval['fingerprint'], 'rows': approval['rows'],
            'queued_by': request.user, 'queued_at': timezone.now(),
        })
        AuditLog.record(request.user, 'Queued for Payload', 'TransactionFile', file.pk,
                        f'{file.file_number} — queue item #{item.pk}, {len(item.rows)} agent(s).')
        messages.success(request, 'Added to Payload. No payment has been recorded.')
    return redirect('payload_queue')


@transaction.atomic
def complete_payload(request, pk):
    file = get_object_or_404(_broker_payment_files(request.user).select_for_update(), pk=pk)
    item = get_object_or_404(PayloadItem, file=file)
    if not _payload_preview(item):
        messages.error(request, 'This item is no longer pending or needs a new review in Billing.')
        return redirect('payload_queue')
    return file_payout_push(request, pk, from_payload=True)


def file_payout_push(request, pk, *, from_payload=False):
    from agents.cap_engine import cap_spec_enabled

    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related('agent__user').prefetch_related(
            'agent_assignments__agent', 'agent_payouts__agent', 'review_comments__author',
        ),
        pk=pk,
    )
    spec_mode = cap_spec_enabled()
    preview = payout_push_preview(file, actor=request.user)
    modal = not from_payload and request.GET.get('tab') == 'billing'
    form = PayoutPushForm(
        request.POST or None,
        initial={'preview_token': preview.get('preview_token', ''),
                 'payment_method': 'payload' if from_payload else 'e_transfer'},
    )
    if request.method == 'POST' and form.is_valid():
        try:
            if form.planning:
                if not modal:
                    raise ValueError('Set the planned payout date from Billing.')
                plan_file_payout(file, actor=request.user, payout_date=form.cleaned_data['payout_date'],
                                 preview_token=form.cleaned_data['preview_token'])
                messages.success(request, 'Expected payout date saved. No payment recorded.')
                return redirect(f'{file.get_absolute_url()}?tab=billing#payout-closing')
            result = _record_payout(file, request.user, form, from_payload=from_payload)
        except (ValueError, PermissionError) as exc:
            error_message = str(exc)
            # Show the authoritative updated preview and require fresh explicit
            # confirmation while preserving payment reference/notes entered.
            preview = payout_push_preview(file, actor=request.user)
            initial = {
                'preview_token': preview.get('preview_token', ''),
                'payout_date': request.POST.get('payout_date') or timezone.localdate(),
                'payment_method': request.POST.get('payment_method') or 'e_transfer',
                'reference': request.POST.get('reference', ''),
                'notes': request.POST.get('notes', ''),
            }
            form = PayoutPushForm(initial=initial)
            form.cleaned_data = {}
            form.add_error(None, error_message)
        else:
            posted_rows = result.get('rows') or []
            if result['already_posted']:
                messages.info(
                    request,
                    'That payout Push was already recorded. No duplicate payout entries were created.',
                )
            else:
                messages.success(
                    request,
                    f'Payout recorded for {len(posted_rows)} agent(s) dated '
                    f'{form.cleaned_data["payout_date"]}. This is an office record only; '
                    'no bank transfer or trust entry was created.',
                )
            if from_payload:
                return redirect('payload_queue')
            if modal:
                return redirect(f'{file.get_absolute_url()}?tab=billing#payout-closing')
            if spec_mode:
                return redirect(f'/files/{file.pk}/payout-push/?recorded=1')
            return redirect(f'{file.get_absolute_url()}?tab=details')
    if modal and request.method == 'POST':
        context = _detail_context(request, file, False)
        if context['payout_preview']['can_push'] and context['broker_payout_approval']['approved']:
            context['payment_form'] = form
        else:
            messages.error(request, 'Payout requirements changed. Review Billing again.')
        return render(request, 'transactions/file_detail.html', context)
    # Always render the latest authoritative preview after a failed POST.
    if request.method != 'GET':
        preview = payout_push_preview(file, actor=request.user)
    broker_approval = payout_approval_state(file, preview=preview)
    return render(request, 'transactions/payout_push.html', {
        'from_payload': from_payload,
        'file': file,
        'preview': preview,
        'form': form,
        'correction_form': PayoutCorrectionForm(),
        'cap_spec_mode': spec_mode,
        'broker_approval': broker_approval,
        'broker_approved': broker_approval['approved'],
    })


@require_POST
def trust_cheque_preview(request, pk):
    """Render a sample from the open form without posting a payment."""
    from transactions.cheque_voucher import trust_cheque_pdf

    file = get_object_or_404(
        _broker_payment_files(request.user), pk=pk, review_status='approved',
    )
    kind = request.POST.get('payment_type')
    purposes = {
        'seller_lawyer': "Seller's lawyer",
        'outside_brokerage': 'Outside brokerage commission',
        'listing_brokerage': 'Deposit to listing brokerage',
        'brokerage_account': 'Transfer to brokerage chequing',
        'deposit_refund': 'Authorized deposit refund',
        'trust_return': 'Return of trust funds',
    }
    if request.POST.get('method') != 'cheque' or kind not in purposes:
        return JsonResponse({'error': 'Select Cheque on an eligible trust payment.'}, status=400)
    form = TrustPayoutForm(request.POST, request.FILES)
    for field in ('paid_to', 'cheque_date', 'reference'):
        form.fields[field].required = True
    if not form.is_valid():
        field, errors = next(iter(form.errors.items()))
        label = form[field].label if field in form.fields else 'Payment'
        return JsonResponse({'error': f'{label}: {errors[0]}', 'field': field}, status=400)
    sources = {}
    for key in ('refund_of_deposit', 'refund_of_balance_payment'):
        value = request.POST.get(key)
        if value and (not value.isdecimal() or len(value) > 18 or int(value) < 1):
            return JsonResponse({'error': 'Choose an original receipt.'}, status=400)
        sources[key] = int(value) if value else None
    payment = form.save(commit=False)
    purpose = purposes[kind]
    try:
        # Some legacy validation helpers initialise missing trust profiles.
        # A sample must leave the database untouched even in that case.
        with transaction.atomic():
            validate_trust_payout_fields(
                file, payment_type=kind, amount_cents=payment.amount_cents,
                date_paid=payment.date_paid or timezone.localdate(),
                cheque_date=payment.cheque_date, date_cleared=payment.date_cleared,
                paid_to=payment.paid_to, reference=payment.reference,
                method='cheque', notes=payment.notes, scan=payment.scan,
                refund_deposit_id=sources['refund_of_deposit'],
                refund_balance_payment_id=sources['refund_of_balance_payment'],
                instruction_date=payment.instruction_date,
                refund_recipient_type=payment.refund_recipient_type,
            )
            if (kind in {'outside_brokerage', 'brokerage_account', 'seller_lawyer'}
                    and not listing_brokerage_transfer_applies(file)):
                summary = commission_payout_summary(file)
                allowed, limit = {
                    'outside_brokerage': ('can_record_outside', 'outside_cap_cents'),
                    'brokerage_account': ('can_transfer', 'transfer_cap_cents'),
                    'seller_lawyer': ('can_record_lawyer', 'excess_cents'),
                }[kind]
                if not summary[allowed] or payment.amount_cents > summary[limit]:
                    raise ValueError('This payment is no longer available. Refresh the Trust tab.')
                if kind == 'seller_lawyer' and summary['is_new_home']:
                    purpose = "Builder's lawyer"
            transaction.set_rollback(True)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    response = HttpResponse(trust_cheque_pdf(file, payment, purpose), content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="trust-cheque-sample.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response


def file_cheque_preview(request, pk):
    """P05/P06: sample-only cheque voucher selection, HTML preview and PDF.

    Admin-only, read-only. Never issues a cheque, records a payment, posts a
    trust debit or enables Payload. Physical cheque stock dimensions remain
    pending, so every output is clearly marked SAMPLE for plain-paper review.
    """
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    from urllib.parse import urlencode
    from transactions.cheque_voucher import (
        build_voucher_pdf, voucher_from_payout, voucher_from_preview_row,
    )
    from transactions.models import AgentPayout
    from transactions.operations import payout_push_preview
    file = get_object_or_404(
        TransactionFile.objects.select_related('agent__user'), pk=pk,
    )
    payouts_qs = file.agent_payouts.filter(kind='payout').select_related(
        'agent',
    ).order_by('payout_date', 'pk')
    date_from_raw = (request.GET.get('date_from') or '').strip()
    date_to_raw = (request.GET.get('date_to') or '').strip()
    date_from = parse_date(date_from_raw) if date_from_raw else None
    date_to = parse_date(date_to_raw) if date_to_raw else None
    filter_error = ''
    if date_from_raw and date_from is None:
        filter_error = f'"{date_from_raw}" is not a valid From date.'
    elif date_to_raw and date_to is None:
        filter_error = f'"{date_to_raw}" is not a valid To date.'
    elif date_from and date_to and date_from > date_to:
        filter_error = 'The From date must be on or before the To date.'
    if filter_error:
        date_from = date_to = None
    else:
        if date_from:
            payouts_qs = payouts_qs.filter(payout_date__gte=date_from)
        if date_to:
            payouts_qs = payouts_qs.filter(payout_date__lte=date_to)
    available_payouts = list(payouts_qs)

    selected_raw = request.GET.getlist('payout')
    selected_ids = []
    for raw in selected_raw:
        for part in str(raw).split(','):
            part = part.strip()
            if part.isdigit() and int(part) not in selected_ids:
                selected_ids.append(int(part))
    selected_payouts = [
        payout for payout in available_payouts
        if payout.pk in set(selected_ids)
    ]
    sample_requested = request.GET.get('sample') == '1'
    vouchers = [voucher_from_payout(file, payout) for payout in selected_payouts]
    preview = payout_push_preview(file)
    forecast_rows = preview.get('rows') or []
    sample_agent = request.GET.get('agent')
    if sample_requested and not vouchers:
        if sample_agent is not None:
            forecast_rows = [row for row in forecast_rows if str(getattr(row.get('agent'), 'pk', None)) == sample_agent]
        vouchers = [
            voucher_from_preview_row(file, row) for row in forecast_rows
        ]
    if vouchers and request.GET.get('format') == 'pdf':
        pdf = build_voucher_pdf(vouchers)
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="sample-cheque-voucher-{file.pk}.pdf"'
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response

    selected_query = [('payout', str(payout.pk)) for payout in selected_payouts]
    if sample_requested and not selected_payouts:
        selected_query.append(('sample', '1'))
        if sample_agent is not None:
            selected_query.append(('agent', sample_agent))
    if date_from:
        selected_query.append(('date_from', date_from.isoformat()))
    if date_to:
        selected_query.append(('date_to', date_to.isoformat()))
    preview_query = urlencode(selected_query)
    pdf_query = urlencode(selected_query + [('format', 'pdf')])
    return render(request, 'transactions/cheque_preview.html', {
        'file': file,
        'available_payouts': available_payouts,
        'selected_ids': [payout.pk for payout in selected_payouts],
        'vouchers': vouchers,
        'sample_requested': sample_requested,
        'forecast_rows': forecast_rows,
        'date_from': date_from_raw,
        'date_to': date_to_raw,
        'filter_error': filter_error,
        'preview_query': preview_query,
        'pdf_query': pdf_query,
        'broker_approval': payout_approval_state(file, preview=preview),
    })


@require_POST
def file_payout_correction(request, pk, payout_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    payout = get_object_or_404(AgentPayout, pk=payout_pk, file=file)
    form = PayoutCorrectionForm(request.POST)
    if form.is_valid():
        try:
            adjustment, already = correct_agent_payout(
                payout, actor=request.user,
                adjustment_date=form.cleaned_data['adjustment_date'],
                amount_cents=to_cents(form.cleaned_data['amount']),
                reason=form.cleaned_data['reason'],
                reference=form.cleaned_data.get('reference', ''),
            )
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            if already:
                messages.info(request, 'That payout correction was already recorded.')
            else:
                messages.success(
                    request,
                    'Audited payout correction recorded. The original posted payout was not changed.',
                )
    else:
        messages.error(request, 'Enter a valid correction date, non-zero amount and reason.')
    return redirect(f'{file.get_absolute_url()}?tab=details')


@require_POST
def file_details_update(request, pk):
    """Admin-only POST for the Details tab fields."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status in {'void', 'cancelled'}:
        messages.error(
            request,
            'Voided or cancelled files cannot be edited here.'
            + (' Manage trust from the Trust tab.' if file.status == 'cancelled' else ''),
        )
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(
            request,
            'Completed / 100% files are locked against ordinary detail edits. '
            'Reopen completion with a reason first.',
        )
        return redirect(f'{file.get_absolute_url()}?tab=details')
    previous_commission_note = file.commission_note
    form = FileDetailsForm(request.POST, instance=file)
    if form.is_valid():
        form.save()
        AuditLog.record(request.user, 'File details updated', 'TransactionFile', file.pk,
                        f'{file.file_number} details updated')
        if file.commission_note != previous_commission_note:
            AuditLog.record(
                request.user, 'Commission note updated', 'TransactionFile', file.pk,
                f'{file.file_number}: office-only commission note changed; content not audited.',
            )
        messages.success(request, 'File details have been saved.')
        return redirect(f"{file.get_absolute_url()}?tab=details&edit=1")

    messages.error(request, 'Please correct the errors below.')
    context = _detail_context(request, file, False)
    context['details_form'] = form
    context['details_editing'] = True
    return render(request, 'transactions/file_detail.html', context)


@require_POST
def trust_record_update(request, pk):
    """Admin-only POST for the editable Trust deposit record."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status == 'void':
        messages.error(request, 'Trust changes are not available for voided files.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(
            request,
            'This file is Completed / 100% and locked against financial changes. '
            'Reopen completion with a reason first.',
        )
        return redirect(f'{file.get_absolute_url()}?tab=details')
    imported = file.trust_deposits.filter(legacy_imported=True).first()
    if imported is not None and imported.is_posted:
        messages.error(
            request,
            'This original record is already confirmed as trust history and cannot be '
            'changed here. Record a correction for review instead.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    form = TrustBalanceRecordForm(request.POST, instance=file)
    if form.is_valid():
        date_error = ''
        today = timezone.localdate()
        received = form.cleaned_data.get('date_cheque_received')
        deposited = form.cleaned_data.get('date_cheque_deposited')
        if received and received > today:
            date_error = 'Date received cannot be in the future.'
        elif deposited and deposited > today:
            date_error = 'Deposit date cannot be in the future.'
        elif received and deposited and deposited < received:
            date_error = 'Date deposited cannot be earlier than date received.'
        elif deposited and period_is_locked(deposited):
            date_error = 'That trust period is locked. Unlock it with a reason before posting.'
        elif deposited:
            from transactions.trust_workflow import _later_period_block_reason
            date_error = _later_period_block_reason(deposited)
        if not date_error:
            profile = trust_profile_for(file)
            if imported is not None and imported.is_posted:
                pass
            elif deposited and profile.status != 'open':
                date_error = (
                    'This trust file is on hold or closed; update its trust header '
                    'before posting.' if profile.status == 'on_hold'
                    else 'This trust file is closed; reopen it before posting.'
                )
        if date_error:
            form.add_error(None, date_error)
            messages.error(request, date_error)
            context = _detail_context(request, file, False)
            context['tab'] = 'trust'
            context['trust_form'] = form
            context['trust_editing'] = True
            return render(request, 'transactions/file_detail.html', context)
        with transaction.atomic():
            form.save()
            if imported is not None:
                imported.amount_cents = file.trust_balance_cents
                imported.date_received = file.date_cheque_received
                imported.date_deposited = file.date_cheque_deposited
                imported.deposited = bool(
                    file.trust_balance_cents and file.date_cheque_deposited
                )
                if imported.is_posted and imported.amount_cents > 0:
                    imported.date_cleared = imported.date_cleared or imported.date_deposited
                if imported.is_posted and imported.receipt_no is None:
                    imported.receipt_no = allocate_receipt_number()
                imported.save()
            AuditLog.record(request.user, 'Trust deposit record updated', 'TransactionFile', file.pk,
                            f'{file.file_number} trust deposit record updated')
        messages.success(request, 'Trust deposit record has been saved.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")

    messages.error(request, 'Please correct the errors below.')
    context = _detail_context(request, file, False)
    context['tab'] = 'trust'
    context['trust_form'] = form
    context['trust_editing'] = True
    return render(request, 'transactions/file_detail.html', context)


def _trust_admin_file(request, pk):
    """Shared admin-only guard for the Trust tab mutations."""
    if not is_office_user(request.user):
        return None, redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status == 'void':
        messages.error(request, 'Trust changes are not available for voided files.')
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(
            request,
            'This file is Completed / 100% and locked against financial changes. '
            'Reopen completion with a reason first.',
        )
        return None, redirect(f'{file.get_absolute_url()}?tab=details')
    return file, None


def _duplicate_credit_exists(model, file, record, exclude_pk=None):
    qs = model.objects.filter(
        file=file,
        amount_cents=record.amount_cents,
        date_received=record.date_received,
        date_deposited=record.date_deposited,
        reference__iexact=(record.reference or '').strip(),
    )
    if model is TrustDeposit:
        qs = qs.filter(payer__iexact=(record.payer or '').strip())
    else:
        qs = qs.filter(payer__iexact=(record.payer or '').strip())
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.exists()


def _render_trust_with_errors(request, file, **extra):
    if request.headers.get('X-Trust-Upload'):
        for name in ('trust_deposit_form', 'trust_balance_form'):
            if name in extra:
                return JsonResponse({'errors': extra[name].errors}, status=422)
    context = _detail_context(request, file, False)
    context['tab'] = 'trust'
    context.update(extra)
    if 'trust_deposit_form' in extra:
        context['trust_deposit_late'] = _trust_form_is_late(
            context.get('trust_deposit_form'),
        )
    if 'trust_balance_form' in extra:
        context['trust_balance_late'] = _trust_form_is_late(
            context.get('trust_balance_form'),
        )
    return render(request, 'transactions/file_detail.html', context)


def _void_pending_entry(request, pk, kind, entry_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    model = {
        'deposit': TrustDeposit, 'balance': TrustBalancePayment,
        'payout': TrustPayout,
    }[kind]
    entry = get_object_or_404(model, pk=entry_pk, file=file)
    reason = (
        request.POST.get('reason') or request.POST.get('void_reason') or ''
    ).strip()
    try:
        _, already = void_trust_entry(entry, reason=reason, actor=request.user)
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'This entry was already voided. No duplicate action was recorded.')
        else:
            messages.success(
                request,
                'Pending entry voided. The original amount, dates, reference and '
                'history were preserved.',
            )
    return redirect(f"{file.get_absolute_url()}?tab=trust")


@require_POST
def trust_entry_void(request, pk, kind, entry_pk):
    if kind not in {'deposit', 'balance', 'payout'}:
        raise Http404('Unknown trust entry kind.')
    return _void_pending_entry(request, pk, kind, entry_pk)


@require_POST
@transaction.atomic
def trust_deposit_correct(request, pk, deposit_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    deposit = get_object_or_404(TrustDeposit, file=file, pk=deposit_pk, is_void=False)
    form = PostedDepositForm(request.POST, request.FILES, deposit=deposit)
    if form.is_valid():
        try:
            record = correct_trust_deposit(
                form.save(commit=False), scan=request.FILES.get('scan'),
                remove_scan=form.cleaned_data.get('remove_scan', False), actor=request.user,
            )
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, 'Deposit copy attached.' if record.pk == deposit.pk
                             else 'Deposit corrected.')
            target = f'{file.get_absolute_url()}?tab=trust#trust-row-deposit-{record.pk}'
            if request.headers.get('X-Trust-Upload'):
                return JsonResponse({'redirect': target})
            return redirect(target)
    return _render_trust_with_errors(
        request, file, trust_deposit_form=form, trust_deposit_editing=str(deposit.pk),
    )


@require_POST
@transaction.atomic
def trust_deposit_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    deposit_raw = (request.POST.get('deposit') or '').strip()
    instance = None
    if deposit_raw.isdigit():
        instance = get_object_or_404(TrustDeposit, pk=int(deposit_raw), file=file)
        if instance.is_posted or instance.is_void:
            messages.error(
                request,
                'A posted or voided trust entry cannot be changed. '
                'Record a correction for review instead.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust")
    if file.offer_number > 1 and not file.offer_date and instance is None:
        messages.error(request, 'Enter the next accepted offer before adding a new receipt.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    if file.status == 'cancelled' and instance is None:
        messages.error(
            request,
            'New trust deposits are not allowed on a cancelled file; use the '
            'refund/return workflow for any remaining trust funds.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    form = TrustDepositForm(request.POST, request.FILES or None, instance=instance)
    legacy_cleared_raw = (request.POST.get('date_cleared') or '').strip()
    legacy_cleared = parse_date(legacy_cleared_raw) if legacy_cleared_raw else None
    if legacy_cleared_raw and legacy_cleared is None:
        form.add_error(None, 'Enter a valid date cleared.')
    if form.is_valid():
        record = form.save(commit=False)
        record.file = file
        record.created_by = request.user
        # Legacy submissions can explicitly specify outstanding receipts.
        # The current form uses Date deposited as the confirmation.
        if 'date_cleared' in request.POST:
            record.date_cleared = legacy_cleared
        elif record.is_posted and record.amount_cents > 0:
            record.date_cleared = record.date_deposited
        if form.cleaned_data.get('remove_scan'):
            record.scan = None
        if not record.method:
            record.method = 'cheque'
        try:
            with transaction.atomic():
                TrustFileProfile.objects.get_or_create(
                    file=file,
                    defaults={
                        'side': file.representation,
                        'deal_type': file.deal_type or 'resale',
                    },
                )
                TrustFileProfile.objects.filter(file=file).update(
                    updated_at=timezone.now(),
                )
                validate_trust_credit_fields(
                    file,
                    amount_cents=record.amount_cents,
                    date_received=record.date_received,
                    date_deposited=record.date_deposited,
                    date_cleared=record.date_cleared,
                    cheque_date=record.cheque_date,
                    payer=record.payer or '',
                    method=record.method or '',
                    reference=record.reference or '',
                    notes=record.notes or '',
                    migrated=record.migrated,
                    exclude_pk=instance.pk if instance else None,
                    scan=record.scan,
                    late_proof=record.late_proof,
                )
                if record.is_posted and instance is None and _duplicate_credit_exists(
                    TrustDeposit, file, record,
                ):
                    raise ValueError(
                        'A matching trust deposit was already recorded. This looks like '
                        'a duplicate submission; no second entry was posted.'
                    )
                if record.is_posted and not record.receipt_no:
                    record.receipt_no = allocate_receipt_number()
                record.save()
                if record.date_received and record.date_deposited and (record.date_deposited - record.date_received).days > 1:
                    messages.warning(request, 'More than one day elapsed between receipt and deposit. Check the dates.')
                AuditLog.record(
                    request.user, 'Trust entry saved', 'TrustDeposit', record.pk,
                    f'{file.file_number}: {record.amount_cents or 0} cents, '
                    f'{"counted" if record.is_posted else "not counted yet"}'
                    + (
                        f'; adjustment reason: {(record.notes or "").strip()}'
                        if (record.amount_cents or 0) < 0 else ''
                    )
                    + (' [migrated/historical]' if record.migrated else ''),
                )
        except ValueError as exc:
            form.add_error(None, str(exc))
        except IntegrityError:
            form.add_error(None, 'That receipt number is already in use. No entry was posted.')
        else:
            if record.is_posted:
                messages.success(
                    request,
                    'Trust entry confirmed and added to the trust history.'
                    if record.amount_cents > 0
                    else 'Trust adjustment recorded and added to the trust history.',
                )
            else:
                messages.success(
                    request,
                    'Trust entry recorded. It is not counted in Current Trust until a '
                    'deposit date is entered.',
                )
            target = f"{file.get_absolute_url()}?tab=trust#trust-row-deposit-{record.pk}"
            if request.headers.get('X-Trust-Upload'):
                return JsonResponse({'redirect': target})
            return redirect(target)
    return _render_trust_with_errors(
        request, file, trust_deposit_form=form, trust_deposit_editing=deposit_raw or 'add',
    )


@require_POST
def trust_deposit_delete(request, pk, deposit_pk):
    """Compatibility route: saved pending entries are voided, never deleted."""
    return _void_pending_entry(request, pk, 'deposit', deposit_pk)


@require_POST
def trust_balance_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payment_raw = (request.POST.get('payment') or '').strip()
    instance = None
    if payment_raw.isdigit():
        instance = get_object_or_404(TrustBalancePayment, pk=int(payment_raw), file=file)
        if instance.is_posted or instance.is_void:
            messages.error(
                request,
                'A posted or voided balance payment cannot be changed. '
                'Record a correction for review instead.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust")
    if file.offer_number > 1 and not file.offer_date and instance is None:
        messages.error(request, 'Enter the next accepted offer before adding a new receipt.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    if file.status == 'cancelled' and instance is None:
        messages.error(
            request,
            'New balance receipts are not allowed on a cancelled file; use the '
            'refund/return workflow for remaining trust funds.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    form = TrustBalancePaymentForm(
        request.POST, request.FILES or None, instance=instance,
        transaction_file=file,
    )
    legacy_cleared_raw = (request.POST.get('date_cleared') or '').strip()
    legacy_cleared = parse_date(legacy_cleared_raw) if legacy_cleared_raw else None
    if legacy_cleared_raw and legacy_cleared is None:
        form.add_error(None, 'Enter a valid date cleared.')
    if form.is_valid():
        record = form.save(commit=False)
        record.file = file
        record.created_by = request.user
        # Legacy submissions can explicitly specify outstanding receipts.
        # The current form uses Date deposited as the confirmation.
        if 'date_cleared' in request.POST:
            record.date_cleared = legacy_cleared
        elif record.is_posted and record.amount_cents > 0:
            record.date_cleared = record.date_deposited
        if form.cleaned_data.get('remove_scan'):
            record.scan = None
        if not record.method:
            record.method = 'cheque'
        if not (record.payer or '').strip():
            record.payer = record.received_from or ''
        try:
            with transaction.atomic():
                TrustFileProfile.objects.get_or_create(
                    file=file,
                    defaults={
                        'side': file.representation,
                        'deal_type': file.deal_type or 'resale',
                    },
                )
                TrustFileProfile.objects.filter(file=file).update(
                    updated_at=timezone.now(),
                )
                validate_trust_credit_fields(
                    file,
                    amount_cents=record.amount_cents,
                    date_received=record.date_received,
                    date_deposited=record.date_deposited,
                    date_cleared=record.date_cleared,
                    cheque_date=record.cheque_date,
                    balance_payment=True,
                    payer=record.payer or record.received_from or '',
                    method=record.method or '',
                    reference=record.reference or '',
                    notes=record.notes or '',
                    migrated=record.migrated,
                    exclude_pk=instance.pk if instance else None,
                    scan=record.scan,
                    late_proof=record.late_proof,
                )
                if record.is_posted and instance is None and _duplicate_credit_exists(
                    TrustBalancePayment, file, record,
                ):
                    raise ValueError(
                        'A matching balance receipt was already recorded. This looks like '
                        'a duplicate submission; no second entry was posted.'
                    )
                if record.is_posted and not record.receipt_no:
                    record.receipt_no = allocate_receipt_number()
                record.save()
                if record.date_received and record.date_deposited and (record.date_deposited - record.date_received).days > 1:
                    messages.warning(request, 'More than one day elapsed between receipt and deposit. Check the dates.')
                AuditLog.record(
                    request.user, 'Balance entry saved', 'TrustBalancePayment', record.pk,
                    f'{file.file_number}: {record.amount_cents or 0} cents, '
                    f'{"counted" if record.is_posted else "not counted yet"}'
                    + (
                        f'; adjustment reason: {(record.notes or "").strip()}'
                        if (record.amount_cents or 0) < 0 else ''
                    )
                    + (' [migrated/historical]' if record.migrated else ''),
                )
        except ValueError as exc:
            form.add_error(None, str(exc))
        except IntegrityError:
            form.add_error(None, 'That receipt number is already in use. No entry was posted.')
        else:
            if record.is_posted:
                messages.success(
                    request,
                    'Balance entry confirmed and added to the trust history.'
                    if record.amount_cents > 0
                    else 'Trust adjustment recorded and added to the trust history.',
                )
            else:
                messages.success(
                    request,
                    'Cheque saved as pending. Edit and confirm the actual dates when deposited.'
                    if record.planned_received or record.planned_deposit else
                    'Balance entry recorded. It is not counted in Current Trust until a '
                    'deposit date is entered.',
                )
            target = f"{file.get_absolute_url()}?tab=trust#trust-row-balance-{record.pk}"
            if request.headers.get('X-Trust-Upload'):
                return JsonResponse({'redirect': target})
            return redirect(target)
    return _render_trust_with_errors(
        request, file, trust_balance_form=form, trust_balance_editing=payment_raw or 'add',
    )


@require_POST
def trust_balance_delete(request, pk, payment_pk):
    """Compatibility route: saved pending entries are voided, never deleted."""
    return _void_pending_entry(request, pk, 'balance', payment_pk)


@require_POST
def trust_payout_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payout_raw = (request.POST.get('payout') or '').strip()
    instance = None
    if payout_raw.isdigit():
        instance = get_object_or_404(TrustPayout, pk=int(payout_raw), file=file)
        if instance.is_posted or instance.is_void:
            messages.error(
                request,
                'A posted or voided payout cannot be changed. '
                'Record a correction for review instead.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust")
    form = TrustPayoutForm(request.POST, request.FILES or None, instance=instance)
    payment_type = (request.POST.get('payment_type') or 'other').strip()
    allowed_direct_purposes = {'deposit_refund', 'trust_return'}
    if listing_brokerage_transfer_applies(file):
        allowed_direct_purposes.update({'listing_brokerage', 'seller_lawyer'})
    if (
        payment_type in {'listing_brokerage', 'seller_lawyer'}
        and listing_brokerage_transfer_applies(file)
    ):
        form.configure_deposit_transfer()
    if payment_type == 'other':
        form.add_error(
            None,
            'Choose an approved trust payment purpose. Unrestricted other payments are not allowed.',
        )
    elif payment_type == 'agent_payout':
        form.add_error(
            None,
            'Agent commissions must be paid from the brokerage chequing account, '
            'not directly from trust.',
        )
    elif payment_type == 'listing_brokerage' and payment_type not in allowed_direct_purposes:
        form.add_error(None, 'Deposit transfer is only available for eligible Buyer Resale files.')
    elif payment_type not in allowed_direct_purposes:
        form.add_error(
            None,
            'Choose an approved trust payment purpose. Outside brokerage and '
            'commission transfers use the Commission Payout workflow.',
        )
    if payment_type == 'trust_return' and file.status != 'cancelled':
        form.add_error(None, 'Trust returns are only available on cancelled files.')
    raw_refund_deposit = (
        request.POST.get('refund_of_deposit')
        or request.POST.get('refund_deposit_id') or ''
    ).strip()
    raw_refund_balance = (
        request.POST.get('refund_of_balance_payment')
        or request.POST.get('refund_balance_payment_id') or ''
    ).strip()
    refund_deposit_id = None
    refund_balance_payment_id = None
    if raw_refund_deposit:
        if not raw_refund_deposit.isdigit():
            form.add_error(None, 'Choose a valid original deposit for this refund.')
        else:
            refund_deposit_id = int(raw_refund_deposit)
    if raw_refund_balance:
        if not raw_refund_balance.isdigit():
            form.add_error(None, 'Choose a valid original balance payment for this refund.')
        else:
            refund_balance_payment_id = int(raw_refund_balance)
    if form.is_valid():
        record = form.save(commit=False)
        record.file = file
        record.created_by = request.user
        if instance is None:
            record.payment_type = payment_type
        elif (
            listing_brokerage_transfer_applies(file)
            and instance.payment_type in {'listing_brokerage', 'seller_lawyer'}
            and payment_type in {'listing_brokerage', 'seller_lawyer'}
        ):
            record.payment_type = payment_type
        if not record.method:
            record.method = 'cheque'
        if record.payment_type in {'listing_brokerage', 'seller_lawyer'} \
                and listing_brokerage_transfer_applies(file) \
                and not (record.paid_to or '').strip():
            record.paid_to = authorized_buyer_deposit_transfer_name(
                file, record.payment_type, profile=trust_profile_for(file),
            )
        try:
            with transaction.atomic():
                TrustFileProfile.objects.get_or_create(
                    file=file,
                    defaults={
                        'side': file.representation,
                        'deal_type': file.deal_type or 'resale',
                    },
                )
                TrustFileProfile.objects.filter(file=file).update(
                    updated_at=timezone.now(),
                )
                validate_trust_payout_fields(
                    file,
                    payment_type=record.payment_type,
                    amount_cents=record.amount_cents,
                    date_paid=record.date_paid,
                    date_cleared=record.date_cleared,
                    paid_to=record.paid_to or '',
                    method=record.method or '',
                    reference=record.reference or '',
                    notes=record.notes or '',
                    scan=record.scan if record.scan else (
                        request.FILES.get('scan') if request.FILES else None
                    ),
                    cheque_date=record.cheque_date,
                    migrated=record.migrated,
                    exclude_pk=instance.pk if instance else None,
                    refund_deposit_id=refund_deposit_id,
                    refund_balance_payment_id=refund_balance_payment_id,
                    instruction_date=record.instruction_date,
                    refund_recipient_type=record.refund_recipient_type or '',
                )
                if record.is_posted and instance is None:
                    duplicate = TrustPayout.objects.filter(
                        file=file, payment_type=record.payment_type,
                        amount_cents=record.amount_cents, date_paid=record.date_paid,
                        paid_to__iexact=(record.paid_to or '').strip(),
                        reference__iexact=(record.reference or '').strip(),
                    ).exists()
                    if duplicate:
                        raise ValueError(
                            'A matching trust payment was already recorded. This looks '
                            'like a duplicate submission; no second payment was posted.'
                        )
                refund_plan = None
                if record.payment_type in {'deposit_refund', 'trust_return'} \
                        and record.date_paid is not None:
                    refund_plan = refund_plan_for_payment(
                        file, payment_type=record.payment_type,
                        payee=record.paid_to or '',
                        amount_cents=record.amount_cents,
                        date_paid=record.date_paid,
                        scan=record.scan if record.scan else (
                            request.FILES.get('scan') if request.FILES else None
                        ),
                        refund_deposit_id=refund_deposit_id,
                        refund_balance_payment_id=refund_balance_payment_id,
                        exclude_payout_id=instance.pk if instance else None,
                    )
                    primary = refund_primary_fields(refund_plan)
                    if refund_plan:
                        record.refund_of_deposit = primary['refund_of_deposit']
                        record.refund_of_balance_payment = primary['refund_of_balance_payment']
                        record.refund_recipient_type = (
                            record.refund_recipient_type
                            or primary['refund_recipient_type']
                        )
                record.save()
                if refund_plan:
                    create_refund_allocations(
                        record, refund_plan, actor=request.user,
                    )
                if (
                    listing_brokerage_transfer_applies(file)
                    and record.payment_type in {'listing_brokerage', 'seller_lawyer'}
                ):
                    transfer_label = (
                        'Deposit transferred to Listing Brokerage'
                        if record.payment_type == 'listing_brokerage'
                        else "Deposit transferred to Seller's Lawyer"
                    )
                    audit_summary = (
                        f'{file.file_number}: {transfer_label} — '
                        f'{record.paid_to or "recipient"}, '
                        f'{record.amount_cents or 0} cents '
                        f'{"counted" if record.is_posted else "not counted yet"}'
                        + (' [migrated/historical]' if record.migrated else '')
                    )
                else:
                    audit_summary = (
                        f'{file.file_number}: {record.amount_cents or 0} cents paid to '
                        f'{record.paid_to or "payee"}, '
                        f'{"counted" if record.is_posted else "not counted yet"}'
                        + (' [migrated/historical]' if record.migrated else '')
                    )
                AuditLog.record(
                    request.user,
                    'Trust return saved' if record.payment_type == 'trust_return'
                    else 'Trust payout saved',
                    'TrustPayout', record.pk,
                    audit_summary,
                )
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            if record.is_posted:
                if not record.ledger_date:
                    success_message = 'Cheque recorded. Funds reserved until bank clearance.'
                elif record.payment_type == 'trust_return':
                    success_message = (
                        'Trust return confirmed and recorded as a trust debit.'
                    )
                elif (
                    listing_brokerage_transfer_applies(file)
                    and record.payment_type in {'listing_brokerage', 'seller_lawyer'}
                ):
                    success_message = (
                        'Deposit transfer confirmed and recorded as a trust debit.'
                    )
                else:
                    success_message = 'Payout confirmed and recorded as a trust debit.'
                messages.success(request, success_message)
            else:
                messages.success(
                    request,
                    'Payout recorded. It is not counted in Current Trust until a '
                    'date paid is entered.',
                )
            return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-payout-{record.pk}")
    messages.error(request, 'Please correct the payout errors below.')
    if payment_type == 'trust_return':
        return _render_trust_with_errors(
            request, file, return_trust_form=form, return_trust_editing=True,
        )
    return _render_trust_with_errors(
        request, file, trust_payout_form=form, trust_payout_editing=payout_raw or 'add',
        trust_payout_transfer_mode=(
            payment_type in {'listing_brokerage', 'seller_lawyer'}
            and listing_brokerage_transfer_applies(file)
        ),
        trust_payout_transfer_purpose=payment_type,
        trust_payout_form_purpose=(
            payment_type if payment_type in {'deposit_refund', 'trust_return'}
            else 'deposit_refund'
        ),
    )


@require_POST
def trust_payout_delete(request, pk, payout_pk):
    """Compatibility route: saved pending entries are voided, never deleted."""
    return _void_pending_entry(request, pk, 'payout', payout_pk)


@require_POST
def trust_outside_brokerage_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    instance = OutsideBrokeragePayment.objects.filter(file=file).first()
    form = OutsideBrokerageForm(request.POST, instance=instance, transaction_file=file)
    if form.is_valid():
        record = form.save(commit=False)
        record.file = file
        record.save()
        AuditLog.record(
            request.user, 'Outside brokerage record saved', 'OutsideBrokeragePayment',
            record.pk,
            f'{file.file_number}: amount state {record.amount_state}, status {record.status}',
        )
        messages.success(
            request,
            'Outside brokerage record saved. No trust debit was posted.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    messages.error(request, 'Please correct the outside brokerage errors below.')
    return _render_trust_with_errors(
        request, file, outside_form=form, outside_editing=True,
    )


@require_POST
def trust_outside_agreement_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    form = OutsideBrokerageAgreementForm(request.POST, request.FILES or None)
    if form.is_valid():
        data = form.cleaned_data
        try:
            agreement = record_outside_brokerage_agreement(
                file,
                original_entitlement_cents=to_cents(data['original_entitlement']),
                agreed_amount_cents=to_cents(data['agreed_amount']),
                agreement_date=data['agreement_date'],
                supporting_document=data.get('supporting_document'),
                reason=data.get('reason') or '',
                actor=request.user,
            )
        except (ValueError, PermissionError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(
                request,
                'Outside brokerage agreement recorded for review. '
                'Original commission calculation and posting rules were not changed.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust")
    messages.error(request, 'Please correct the outside brokerage agreement errors below.')
    return _render_trust_with_errors(
        request, file, outside_agreement_form=form,
    )


@require_POST
def commission_payout_start(request, pk):
    """Explicit admin action to begin the commission payout from a match."""
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    try:
        start_commission_payout(file, actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        AuditLog.record(
            request.user, 'Commission payout started', 'TransactionFile', file.pk,
            f'{file.file_number}: payout started from a matched trust balance',
        )
        messages.success(
            request,
            'Commission payout started. Record the outside brokerage payment first.'
            if commission_payout_summary(file)['outside_remaining_cents']
            else 'Commission payout started. Transfer the remaining balance to chequing.',
        )
    return redirect(f"{file.get_absolute_url()}?tab=trust#commission-payout")


@require_POST
def commission_payout_recalculate(request, pk):
    """Safely move the payout snapshot forward after a flagged change."""
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    try:
        recalculate_commission_payout(file, actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        AuditLog.record(
            request.user, 'Commission payout recalculated', 'TransactionFile', file.pk,
            f'{file.file_number}: payout snapshot recalculated',
        )
        messages.success(request, 'Commission payout figures recalculated.')
    return redirect(f"{file.get_absolute_url()}?tab=trust")


@require_POST
def commission_payout_payment_save(request, pk):
    """Record one confirmed outgoing commission payout payment."""
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    if file.status == 'cancelled':
        messages.error(
            request,
            'Commission payout steps are not available on a cancelled file. '
            'Use Return Trust in the Trust tab instead.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    if transaction_workflow(file) == WORKFLOW_BUYER_RESALE:
        messages.error(
            request,
            'Buyer deposit transfers are recorded with Transfer Deposit in Trust History.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    payment_type = (request.POST.get('payment_type') or '').strip()
    valid_types = {choice for choice, _ in TrustPayout.PAYMENT_TYPE_CHOICES}
    if payment_type == 'agent_payout':
        messages.error(
            request,
            'Agent commissions must be paid from the brokerage chequing account, '
            'not directly from trust.',
        )
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    if payment_type not in {'outside_brokerage', 'brokerage_account', 'seller_lawyer'} \
            or payment_type not in valid_types:
        messages.error(request, 'Choose a valid payout step before recording a payment.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    form = CommissionPayoutPaymentForm(
        request.POST, request.FILES or None, payment_type=payment_type,
    )
    if form.is_valid():
        data = form.cleaned_data
        side = (request.POST.get('side') or '').strip()
        if side not in {'buyer', 'seller'}:
            side = ''
        try:
            record = record_trust_payout(
                file,
                payment_type=payment_type,
                amount_cents=to_cents(data['amount']),
                date_paid=data['date_paid'],
                cheque_date=data.get('cheque_date'),
                date_cleared=data.get('date_cleared'),
                method=data.get('method') or 'cheque',
                scan=data.get('scan') or (
                    request.FILES.get('scan') if request.FILES else None
                ),
                paid_to=data['paid_to'],
                reference=data.get('reference', ''),
                notes=data.get('notes', ''),
                actor=request.user,
                side=side,
                migrated=bool(data.get('migrated')),
            )
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            AuditLog.record(
                request.user, 'Commission payout payment recorded', 'TrustPayout',
                record.pk,
                f'{file.file_number}: {record.entry_type} '
                f'{record.amount_cents} cents to {record.paid_to}',
            )
            messages.success(
                request,
                'Payment recorded and posted as a trust debit.' if record.ledger_date
                else 'Cheque recorded. Funds reserved until bank clearance.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust")
    messages.error(request, 'Please correct the payout payment errors below.')
    if payment_type == 'seller_lawyer':
        return _render_trust_with_errors(request, file, commission_payout_form=form)
    return _render_trust_with_errors(request, file, commission_payout_form=form)


@require_POST
def trust_profile_save(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    profile = trust_profile_for(file)
    previous_status = profile.status
    previous_hold_reason = profile.hold_reason
    previous_acceptance_date = profile.acceptance_date
    previous_listing_deadline = profile.listing_transfer_deadline
    form = TrustFileProfileForm(request.POST, request.FILES or None, instance=profile)
    if form.is_valid():
        saved = form.save(commit=False)
        saved.updated_by = request.user
        release_reason = (
            (request.POST.get('hold_reason') or '').strip()
            if saved.status == 'open' else ''
        )
        if saved.status == 'closed':
            saved.hold_reason = ''
        elif saved.status == 'open':
            saved.hold_reason = ''
        with transaction.atomic():
            saved.save()
            if file.deal_type != saved.deal_type:
                file.deal_type = saved.deal_type
                file.deal_type_review_flagged = False
                file.save(update_fields=['deal_type', 'deal_type_review_flagged', 'updated_at'])
            AuditLog.record(
                request.user, 'Trust file header updated', 'TrustFileProfile', saved.pk,
                f'{file.file_number}: trust file status/header updated '
                f'({previous_status} -> {saved.status}).',
            )
            if (
                saved.acceptance_date != previous_acceptance_date
                or saved.listing_transfer_deadline != previous_listing_deadline
            ):
                AuditLog.record(
                    request.user,
                    'Trust listing transfer deadline recorded',
                    'TrustFileProfile',
                    saved.pk,
                    f'{file.file_number}: acceptance date '
                    f'{previous_acceptance_date or "not recorded"} -> '
                    f'{saved.acceptance_date or "not recorded"}; listing transfer '
                    f'deadline {previous_listing_deadline or "not recorded"} -> '
                    f'{saved.listing_transfer_deadline or "not recorded"} '
                    f'(holiday revision {saved.listing_transfer_deadline_holiday_revision or "legacy"}).',
                )
            if saved.status == 'closed' and previous_status != 'closed':
                AuditLog.record(
                    request.user, 'Trust file closed', 'TransactionFile', file.pk,
                    f'{file.file_number} closed at zero trust balance.',
                )
            elif previous_status == 'on_hold' and saved.status == 'open':
                AuditLog.record(
                    request.user, 'Trust hold released', 'TransactionFile', file.pk,
                    f'{file.file_number}: status on_hold -> open. Reason: {release_reason}',
                )
            elif saved.status == 'on_hold' and previous_status != 'on_hold':
                AuditLog.record(
                    request.user, 'Trust file placed on hold', 'TransactionFile', file.pk,
                    f'{file.file_number}: status {previous_status} -> on_hold. '
                    f'Reason: {saved.hold_reason}',
                )
        messages.success(request, 'Trust file header and status saved.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    messages.error(request, 'Please correct the trust file header errors below.')
    return _render_trust_with_errors(
        request, file, trust_profile_form=form,
    )


@require_POST
def file_acceptance_date_update(request, pk):
    """Record the actual offer acceptance date (one shared source for Details/Trust)."""
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    raw = (request.POST.get('acceptance_date') or '').strip()
    acceptance = parse_date(raw) if raw else None
    if raw and acceptance is None:
        messages.error(request, 'Enter a valid offer acceptance date.')
        return redirect(f'{file.get_absolute_url()}?tab=trust')
    if acceptance and acceptance > timezone.localdate():
        messages.error(request, 'The offer acceptance date cannot be in the future.')
        return redirect(f'{file.get_absolute_url()}?tab=trust')
    changed = set_acceptance_date(file, acceptance, actor=request.user)
    if changed:
        messages.success(request, 'Offer acceptance date saved. The transfer deadline uses this same date.')
    else:
        messages.info(request, 'That offer acceptance date is already recorded.')
    next_tab = (request.POST.get('next_tab') or 'trust').strip()
    if next_tab not in {'trust', 'details'}:
        next_tab = 'trust'
    return redirect(f'{file.get_absolute_url()}?tab={next_tab}')


@require_POST
def file_payout_review(request, pk):
    """Broker-only Broker Review Done sign-off linked to the exact payout figures."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if not is_broker(request.user):
        messages.error(request, 'Only the Broker can set Broker Review Done.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    if file.status in {'void', 'cancelled'} or file.is_completed:
        messages.error(request, 'Broker payout review is not available on this file status.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    approved = (request.POST.get('approved') or '').strip().lower() in {'yes', '1', 'true', 'on'}
    try:
        set_payout_broker_approval(file, request.user, approved)
    except (PermissionError, ValueError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            'Broker Review Done set to Yes for the current payout figures.'
            if approved else 'Broker Review Done set to No.',
        )
    return redirect(f'{file.get_absolute_url()}?tab=billing')


@require_POST
def trust_hold_toggle(request, pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    if request.POST.get('action') == 'hold':
        try:
            set_trust_hold(
                file,
                request.POST.get('hold_reason') or request.POST.get('reason') or '',
                actor=request.user,
            )
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Trust file placed on hold. Payout posting is blocked while on hold.')
    else:
        reason = (
            request.POST.get('reason') or request.POST.get('hold_reason') or ''
        ).strip()
        try:
            release_trust_hold(file, reason, actor=request.user)
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Trust hold released and file returned to Open status.')
    return redirect(f"{file.get_absolute_url()}?tab=trust")


@require_POST
def trust_deposit_clear(request, pk, deposit_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    deposit = get_object_or_404(TrustDeposit, pk=deposit_pk, file=file)
    raw = (request.POST.get('cleared_date') or '').strip()
    cleared_date = parse_date(raw) if raw else timezone.localdate()
    if cleared_date is None:
        messages.error(request, 'Enter a valid date cleared.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        mark_deposit_cleared(deposit, cleared_date, actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Deposit marked cleared. The posted amount was not changed.')
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-deposit-{deposit.pk}")


@require_POST
def trust_balance_clear(request, pk, payment_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payment = get_object_or_404(TrustBalancePayment, pk=payment_pk, file=file)
    raw = (request.POST.get('cleared_date') or '').strip()
    cleared_date = parse_date(raw) if raw else timezone.localdate()
    if cleared_date is None:
        messages.error(request, 'Enter a valid date cleared.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        mark_balance_payment_cleared(payment, cleared_date, actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Balance payment marked cleared. The posted amount was not changed.')
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-balance-{payment.pk}")


@require_POST
def trust_payout_clear(request, pk, payout_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payout = get_object_or_404(TrustPayout, pk=payout_pk, file=file)
    raw = (request.POST.get('cleared_date') or '').strip()
    try:
        cleared_date = parse_date(raw) if raw else (None if payout.cheque_date else timezone.localdate())
    except ValueError:
        cleared_date = None
    if cleared_date is None:
        messages.error(request, 'Enter a valid date cleared.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        mark_payout_cleared(payout, cleared_date, actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Payment marked cleared by the bank. No second trust debit was posted.')
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-payout-{payout.pk}")


@require_POST
@transaction.atomic
def trust_non_trust_receipt_save(request, pk, receipt_pk=None):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    tab = 'billing' if request.POST.get('from') == 'billing' else 'trust'
    url = f'{file.get_absolute_url()}?tab={tab}'
    if not chequing_receipts_editable(file):
        messages.error(request, 'This file is locked for receipt changes.')
        return redirect(url)
    receipt = get_object_or_404(NonTrustReceipt, pk=receipt_pk, file=file) if receipt_pk is not None else None
    if receipt and request.POST.get('action') == 'delete':
        try:
            correct_chequing_receipt(file, receipt.pk, actor=request.user)
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Chequing receipt deleted.')
        return redirect(url)
    form = NonTrustReceiptForm(request.POST, request.FILES or None, receipt=receipt)
    if form.is_valid():
        data = form.cleaned_data
        figures = {
            'amount_cents': to_cents(data['amount']),
            'received_on': data['received_on'],
            'received_time': data.get('received_time'),
            'cheque_date': data.get('cheque_date'),
            'deposited_on': data.get('deposited_on'),
        }
        try:
            if receipt:
                correct_chequing_receipt(file, receipt.pk, actor=request.user, changes=figures)
            else:
                record_non_trust_receipt(
                    file, **figures, source=data['source'], reference=data['reference'],
                    notes=data['notes'], payer=data['payer'], method=data['payment_method'],
                    scan=data.get('scan'), actor=request.user,
                )
        except (ValueError, PermissionError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, 'Chequing receipt updated.' if receipt else
                             'Commission received into chequing recorded. Current Trust is unchanged.')
            if request.headers.get('X-Trust-Upload'):
                return JsonResponse({'redirect': url})
            return redirect(url)
    if request.headers.get('X-Trust-Upload'):
        return JsonResponse({'errors': form.errors}, status=422)
    messages.error(request, 'Please correct the commission receipt errors below.')
    return _render_trust_with_errors(
        request, file, non_trust_form=form, non_trust_editing=True,
    )


def _receipt_entry(file, kind, pk):
    if kind == 'deposit':
        return get_object_or_404(TrustDeposit, pk=pk, file=file)
    if kind == 'balance':
        return get_object_or_404(TrustBalancePayment, pk=pk, file=file)
    raise Http404('Unknown receipt entry.')


def _receipt_display_rows(file, kind, entry):
    return {
        'brokerage_name': RECEIVING_BROKERAGE_NAME,
        'kind': kind,
        'entry': entry,
        'receipt_no': entry.receipt_no,
        'file': file,
        'amount_cents': entry.amount_cents,
        'payer': trust_entry_payer_display(entry),
        'purpose': (entry.notes or '').strip(),
        'method': entry.get_method_display(),
        'reference': entry.reference,
        'date_received': entry.date_received,
        'date_deposited': entry.date_deposited,
        'date_cleared': entry.date_cleared,
        'is_reversal': bool(entry.reverses_payout_id),
    }


def trust_receipt(request, pk, kind, entry_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    entry = _receipt_entry(file, kind, entry_pk)
    attachment = entry.scan if entry.scan else None
    attachment_name = attachment.name.rsplit('/', 1)[-1].lower() if attachment else ''
    is_image = bool(attachment and attachment_name.endswith(('.jpg', '.jpeg', '.png')))
    is_pdf = bool(attachment and attachment_name.endswith('.pdf'))
    return render(request, 'transactions/trust_receipt.html', {
        **_receipt_display_rows(file, kind, entry),
        'title': f'Trust receipt {entry.receipt_no or ""}'.strip(),
        'attachment': attachment,
        'attachment_is_image': is_image,
        'attachment_is_pdf': is_pdf,
        'attachment_preview_url': (
            reverse('trust_attachment_download', kwargs={
                'pk': file.pk, 'kind': kind, 'entry_pk': entry.pk,
            }) + '?inline=1'
        ) if attachment else '',
        'attachment_download_url': (
            reverse('trust_attachment_download', kwargs={
                'pk': file.pk, 'kind': kind, 'entry_pk': entry.pk,
            })
        ) if attachment else '',
    })


def trust_receipt_pdf(request, pk, kind, entry_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    entry = _receipt_entry(file, kind, entry_pk)
    data = _receipt_display_rows(file, kind, entry)
    headers = ['Field', 'Value']
    rows = [
        ['Brokerage', data['brokerage_name']],
        ['Receipt number', data['receipt_no'] or 'Pending'],
        ['File number', file.file_number],
        ['Property address', file.address],
        ['Payer', data['payer']],
        ['Purpose', data['purpose']],
        ['Amount', f"${from_cents(data['amount_cents']):,.2f}"],
        ['Payment method', data['method']],
        ['Reference number', data['reference']],
        ['Date received', data['date_received'].isoformat() if data['date_received'] else ''],
        ['Date deposited', data['date_deposited'].isoformat() if data['date_deposited'] else ''],
        ['Reversal information', (
            f"Reversal credit for payout #{entry.reverses_payout_id}" if data['is_reversal'] else ''
        )],
    ]
    pdf = build_pdf_bytes(
        f"Trust Receipt {entry.receipt_no or ''}".strip(),
        headers, rows, subtitle=f'{file.file_number} — {file.address}',
        landscape_mode=False,
    )
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = (
        f'attachment; filename="trust-receipt-{entry.receipt_no or entry.pk}.pdf"'
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
def trust_receipt_copy(request, pk, kind, entry_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    entry = _receipt_entry(file, kind, entry_pk)
    recipient = (request.POST.get('recipient') or '').strip().lower()
    raw_date = (request.POST.get('sent_on') or '').strip()
    sent_on = parse_date(raw_date) if raw_date else timezone.localdate()
    if sent_on is None or sent_on > timezone.localdate():
        messages.error(request, 'Enter a valid date the receipt copy was sent.')
        return redirect('trust_receipt', pk=file.pk, kind=kind, entry_pk=entry.pk)
    if recipient == 'offeror':
        entry.receipt_sent_offeror_on = sent_on
        entry.save(update_fields=['receipt_sent_offeror_on', 'updated_at'])
        AuditLog.record(
            request.user, 'Trust receipt copy sent recorded', 'TrustDeposit' if kind == 'deposit' else 'TrustBalancePayment',
            entry.pk, f'{file.file_number}: receipt copy sent to offeror on {sent_on}.',
        )
        messages.success(request, 'Receipt copy sent to offeror recorded.')
    elif recipient == 'offeree':
        entry.receipt_sent_offeree_on = sent_on
        entry.save(update_fields=['receipt_sent_offeree_on', 'updated_at'])
        AuditLog.record(
            request.user, 'Trust receipt copy sent recorded', 'TrustDeposit' if kind == 'deposit' else 'TrustBalancePayment',
            entry.pk, f'{file.file_number}: receipt copy sent to offeree on {sent_on}.',
        )
        messages.success(request, 'Receipt copy sent to offeree recorded.')
    else:
        messages.error(request, 'Choose offeror or offeree for the receipt copy.')
    return redirect('trust_receipt', pk=file.pk, kind=kind, entry_pk=entry.pk)


@require_POST
@transaction.atomic
def trust_attach_copy(request, pk, kind, entry_pk):
    from transactions.forms import clean_trust_scan
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    model = {'deposit': TrustDeposit, 'balance': TrustBalancePayment, 'payout': TrustPayout}.get(kind)
    if not model or not resale_settlement(file):
        raise Http404
    entry = get_object_or_404(model, pk=entry_pk, file=file, is_void=False)
    try:
        if not entry.is_posted or entry.has_reversal or entry.scan:
            raise ValidationError('Only a missing copy on an active posted entry can be added.')
        upload = clean_trust_scan(request.FILES.get('scan'))
        if not upload:
            raise ValidationError('Select a cheque copy.')
        entry.scan = upload
        # Evidence alone must not invalidate the settlement's financial snapshot.
        entry.save(update_fields=['scan'])
        AuditLog.record(request.user, 'Cheque copy attached', model.__name__, entry.pk,
                        f'{file.file_number} — supporting document added.')
        messages.success(request, 'Cheque copy attached.')
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(f'{file.get_absolute_url()}?tab=trust#trust-row-{kind}-{entry.pk}')


def trust_attachment_download(request, pk, kind, entry_pk):
    """Admin-only private download for a trust/non-trust attachment."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if kind == 'deposit':
        entry = get_object_or_404(TrustDeposit, pk=entry_pk, file=file)
        attachment = entry.scan
    elif kind == 'deposit_late_proof':
        entry = get_object_or_404(TrustDeposit, pk=entry_pk, file=file)
        attachment = entry.late_proof
    elif kind == 'balance':
        entry = get_object_or_404(TrustBalancePayment, pk=entry_pk, file=file)
        attachment = entry.scan
    elif kind == 'balance_late_proof':
        entry = get_object_or_404(TrustBalancePayment, pk=entry_pk, file=file)
        attachment = entry.late_proof
    elif kind == 'payout':
        entry = get_object_or_404(TrustPayout, pk=entry_pk, file=file)
        attachment = entry.scan
    elif kind == 'non_trust':
        entry = get_object_or_404(NonTrustReceipt, pk=entry_pk, file=file)
        attachment = entry.scan
    elif kind == 'outside_agreement':
        entry = get_object_or_404(OutsideBrokerageAgreement, pk=entry_pk, file=file)
        attachment = entry.supporting_document
    else:
        raise Http404('Unknown attachment type.')
    if not attachment:
        messages.error(request, 'No supporting document is attached to that entry.')
        return redirect(f'{file.get_absolute_url()}?tab=trust')
    filename = attachment.name.rsplit('/', 1)[-1]
    inline = request.GET.get('inline') == '1'
    if inline:
        import mimetypes
        content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        response = FileResponse(
            attachment.open('rb'), as_attachment=False, filename=filename,
            content_type=content_type,
        )
    else:
        response = FileResponse(
            attachment.open('rb'), as_attachment=True, filename=filename,
        )
        response['Content-Type'] = 'application/octet-stream'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def file_financial_summary(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
        ), pk=pk,
    )
    summary = file_trust_summary(file)
    export_format = (request.GET.get('format') or request.GET.get('export') or '').strip().lower()
    headers = ['Section', 'Description', 'Amount / Value', 'Date / Status']
    rows = [
        ['File', f"{file.file_number} — {file.address}", '', file.get_status_display()],
        ['Representation / Deal type',
         f"{file.get_representation_display()} / {file.get_deal_type_display()}",
         '', ''],
        ['Assigned agents', file.assigned_agents_label, '', ''],
        ['Commission calculation snapshot',
         f"Commission {summary['commission_totals']['commission_cents']} cents; "
         f"GST {summary['commission_totals']['gst_cents']} cents; "
         f"Total {summary['commission_totals']['total_cents']} cents",
         _money_summary(summary['commission_totals']['total_cents']), ''],
        ['Current trust balance', '', _money_summary(summary['current_balance_cents']), ''],
        ['Available cleared funds', '', _money_summary(summary['cleared_available_cents']), ''],
    ]
    for row in summary['trust_rows']:
        rows.append([
            'Trust transaction', row.get('particulars', ''),
            _money_summary(
                (row.get('credit_cents') or 0) - (row.get('debit_cents') or 0)
            ),
            row['date'].isoformat() if row.get('date') else '',
        ])
    for adjustment in summary.get('adjustment_details') or []:
        rows.append([
            'Adjustment / correction',
            f"{adjustment.get('adjustment_type', '')} · "
            f"reference {adjustment.get('original_reference') or '—'} · "
            f"reason {adjustment.get('reason') or '—'} · "
            f"administrator {adjustment.get('administrator') or '—'} · "
            f"{adjustment.get('related_reversal') or 'No related reversal'}",
            _money_summary(adjustment.get('signed_cents')),
            adjustment['date'].isoformat() if adjustment.get('date') else '',
        ])
    collection = summary.get('commission_collection') or {}
    rows.extend([
        [
            'Expected commission including GST',
            'Saved Billing total',
            _money_summary(collection.get('expected_cents', 0)), '',
        ],
        [
            'Eligible buyer commission received into chequing',
            'source = buyer_commission only',
            _money_summary(collection.get('eligible_received_cents', 0)),
            collection['collection_date'].isoformat() if collection.get('collection_date') else '',
        ],
        [
            'Outstanding buyer commission',
            collection.get('status') or '',
            (
                _money_summary(collection.get('outstanding_cents'))
                if collection.get('outstanding_cents') is not None else '—'
            ), '',
        ],
        [
            'Other non-trust receipts (not commission)',
            'source = other; does not satisfy commission collection',
            _money_summary(collection.get('other_receipts_cents', 0)), '',
        ],
    ])
    for receipt in summary['non_trust_receipts']:
        rows.append([
            'Commission received into chequing'
            if receipt.source == 'buyer_commission'
            else 'Other non-trust receipt (not commission)',
            receipt.reference or receipt.get_source_display(),
            _money_summary(receipt.amount_cents),
            receipt.received_on.isoformat() if receipt.received_on else '',
        ])
    for payout in summary['chequing_agent_payments']:
        rows.append([
            'Agent payout from chequing', payout['agent'],
            _money_summary(payout['amount_cents']),
            payout['date'].isoformat() if payout.get('date') else '',
        ])
    for payout in summary['agent_payments']:
        rows.append([
            'Legacy direct-trust agent payout (history)',
            payout.get('payee') or payout.get('agent') or '',
            _money_summary(payout.get('amount_cents')),
            payout['date'].isoformat() if payout.get('date') else '',
        ])
    for payout in summary['outside_brokerage_payments']:
        rows.append([
            'Outside brokerage payment', payout.get('payee') or '',
            _money_summary(payout.get('amount_cents')),
            f"{payout['date'].isoformat() if payout.get('date') else ''} "
            f"{payout.get('status', '')}".strip(),
        ])
    for snapshot in file.commission_snapshots.all():
        rows.append([
            f'Commission calculation snapshot v{snapshot.version}',
            f"File {snapshot.file_number}; allocations {len(snapshot.agent_allocations or [])}; "
            f"outside brokerage {_money_summary(snapshot.outside_brokerage_cents)}",
            _money_summary(snapshot.total_commission_cents),
            snapshot.calculated_at.isoformat(),
        ])
    for attachment in summary['attachments']:
        rows.append([
            'Supporting document', attachment['label'],
            attachment['file'].name.rsplit('/', 1)[-1], '',
        ])
    for audit in summary['audit_rows'][:10]:
        rows.append([
            'Audit', audit.action,
            audit.summary[:160], audit.created_at.isoformat(),
        ])
    if export_format in {'xlsx', 'excel'}:
        return HttpResponse(
            build_xlsx_bytes('File Financial Summary', headers, rows),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={
                'Content-Disposition': f'attachment; filename="{file.file_number}-financial-summary.xlsx"',
                'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store',
            },
        )
    if export_format == 'csv':
        return HttpResponse(
            build_csv_bytes(headers, rows), content_type='text/csv; charset=utf-8',
            headers={
                'Content-Disposition': f'attachment; filename="{file.file_number}-financial-summary.csv"',
                'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store',
            },
        )
    if export_format == 'pdf':
        return HttpResponse(
            build_pdf_bytes(
                f'File Financial Summary — {file.file_number}', headers, rows,
                subtitle=file.address,
            ),
            content_type='application/pdf',
            headers={
                'Content-Disposition': f'attachment; filename="{file.file_number}-financial-summary.pdf"',
                'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store',
            },
        )
    return render(request, 'transactions/file_financial_summary.html', {
        'file': file,
        'summary': summary,
        'title': f'File financial summary — {file.file_number}',
    })


def _money_summary(cents):
    return f'${from_cents(cents or 0):,.2f}'


@require_POST
def trust_deposit_reverse(request, pk, deposit_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    deposit = get_object_or_404(TrustDeposit, pk=deposit_pk, file=file)
    raw = (request.POST.get('reversal_date') or '').strip()
    reversal_date = parse_date(raw) if raw else timezone.localdate()
    if reversal_date is None:
        messages.error(request, 'Enter a valid reversal date.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        payout, already = reverse_deposit_nsf(
            deposit, reversal_date=reversal_date, actor=request.user,
            reason=(request.POST.get('reason') or '').strip(),
            reversal_type=(request.POST.get('reversal_type') or 'nsf').strip(),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'This deposit already has an NSF reversal entry.')
        else:
            messages.success(
                request,
                'NSF / returned deposit reversal posted as a new debit entry. '
                'The original deposit was not changed.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-payout-{payout.pk}")
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-deposit-{deposit.pk}")


@require_POST
def trust_payout_reverse(request, pk, payout_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payout = get_object_or_404(TrustPayout, pk=payout_pk, file=file)
    raw = (request.POST.get('reversal_date') or '').strip()
    reversal_date = parse_date(raw) if raw else timezone.localdate()
    if reversal_date is None:
        messages.error(request, 'Enter a valid reversal date.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        entry, already = reverse_payout(
            payout, reversal_date=reversal_date, actor=request.user,
            reason=(request.POST.get('reason') or '').strip(),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'This payout already has a reversal entry.')
        else:
            messages.success(
                request,
                'Payout reversal credit posted as a new trust credit. '
                'The original posted payout was not changed.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-deposit-{entry.pk}")
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-payout-{payout.pk}")


@require_POST
def trust_balance_reverse(request, pk, payment_pk):
    file, denied = _trust_admin_file(request, pk)
    if denied:
        return denied
    payment = get_object_or_404(TrustBalancePayment, pk=payment_pk, file=file)
    raw = (request.POST.get('reversal_date') or '').strip()
    reversal_date = parse_date(raw) if raw else timezone.localdate()
    if reversal_date is None:
        messages.error(request, 'Enter a valid reversal date.')
        return redirect(f"{file.get_absolute_url()}?tab=trust")
    try:
        payout, already = reverse_balance_payment(
            payment, reversal_date=reversal_date, actor=request.user,
            reason=(request.POST.get('reason') or '').strip(),
            reversal_type=(request.POST.get('reversal_type') or 'nsf').strip(),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'This balance payment already has a reversal entry.')
        else:
            messages.success(
                request,
                'Balance payment reversal posted as a new debit entry. '
                'The original posted payment was not changed.',
            )
            return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-payout-{payout.pk}")
    return redirect(f"{file.get_absolute_url()}?tab=trust#trust-row-balance-{payment.pk}")


def _plain_money(cents):
    amount = from_cents(cents or 0)
    if amount < 0:
        return f'-${abs(amount):,.2f}'
    return f'${amount:,.2f}'


def _buyer_trust_summary(file, billing_totals):
    workflow_kind = transaction_workflow(file)
    eligible = listing_brokerage_transfer_applies(file)
    figures = buyer_deposit_transfer_figures(file)
    if eligible:
        held_cents = figures['total_buyer_deposit_cents']
        cleared_cents = figures['cleared_buyer_deposit_cents']
        pending_clearance = figures['pending_clearance_cents']
        listing_paid = figures['transferred_cents']
        refund_paid = figures['refunded_cents']
        unsettled = figures['remaining_transferable_cents']
    else:
        from transactions.trust_workflow import (
            balance_payment_reversed_as_of, deposit_reversed_as_of,
        )
        deposits = list(file.trust_deposits.all()) + list(file.trust_balance_payments.all())
        active_deposits = [
            entry for entry in deposits
            if entry.is_posted and not entry.is_void
            and (entry.amount_cents or 0) > 0
            and not getattr(entry, 'reverses_payout_id', None)
            and not (
                deposit_reversed_as_of(entry)
                if isinstance(entry, TrustDeposit)
                else balance_payment_reversed_as_of(entry)
            )
        ]
        held_cents = sum(entry.amount_cents for entry in active_deposits)
        cleared_cents = sum(
            entry.amount_cents for entry in active_deposits
            if entry.date_cleared
        )
        pending_clearance = max(0, held_cents - cleared_cents)
        listing_paid = figures['transferred_cents']
        refund_paid = figures['refunded_cents']
        unsettled = max(0, cleared_cents - listing_paid - refund_paid)
    expected = billing_totals.get('total_cents') or 0
    commission_collection = buyer_commission_collection_summary(
        file,
        expected_cents=None if workflow_kind == WORKFLOW_BUYER_RESALE else expected,
    )
    commission_received = commission_collection['eligible_received_cents']
    other_non_trust_receipts = commission_collection['other_receipts_cents']
    try:
        profile = file.trust_profile
    except TrustFileProfile.DoesNotExist:
        profile = None
    refused_or_collapsed = bool(
        profile and profile.condition_status == 'collapsed'
    ) or file.status == 'cancelled'
    listing_outstanding = 0 if refused_or_collapsed else unsettled
    refund_outstanding = unsettled if refused_or_collapsed else 0
    deadline = None
    deadline_basis = ''
    deadline_original = None
    overdue_days = 0
    acceptance_date = profile.acceptance_date if profile is not None else None
    today = timezone.localdate()
    if acceptance_date:
        if profile.listing_transfer_deadline_corrected_date:
            deadline = profile.listing_transfer_deadline_corrected_date
            deadline_original = profile.listing_transfer_deadline
            deadline_basis = 'Corrected'
        elif profile.listing_transfer_deadline:
            deadline = profile.listing_transfer_deadline
            deadline_original = deadline
            deadline_basis = 'Recorded'
        else:
            deadline = deposit_deadline(acceptance_date)
            deadline_basis = 'Inferred (legacy)'
        if deadline and today > deadline and (
            listing_outstanding > 0 or refund_outstanding > 0
        ):
            overdue_days = (today - deadline).days
    recipient_map = (
        buyer_deposit_transfer_recipient_map(file, profile=profile)
        if eligible else {'listing_brokerage': [], 'seller_lawyer': []}
    )
    listing_recipients = recipient_map.get('listing_brokerage') or []
    seller_lawyer_recipients = recipient_map.get('seller_lawyer') or []
    authorized_brokerage = listing_recipients[0] if listing_recipients else ''
    authorized_seller_lawyer = (
        seller_lawyer_recipients[0] if seller_lawyer_recipients else ''
    )
    deposit_transfer_available = bool(eligible and not refused_or_collapsed)
    listing_missing_message = (
        'Please add the Listing Brokerage in Contacts.'
        if deposit_transfer_available and not listing_recipients else ''
    )
    seller_lawyer_missing_message = (
        "Please add the Seller's Lawyer in Contacts."
        if deposit_transfer_available and not seller_lawyer_recipients else ''
    )
    block_reason = ''
    transfer_status = 'Not applicable'
    if eligible:
        if refused_or_collapsed:
            transfer_status = 'Deposit refund workflow'
            block_reason = (
                f'Refund available: {_plain_money(refund_outstanding)}.'
                if refund_outstanding > 0 else 'No buyer deposit remains to refund.'
            )
        elif listing_outstanding <= 0 and listing_paid > 0:
            if pending_clearance > 0:
                transfer_status = 'Awaiting deposit clearance'
                block_reason = ''
            else:
                transfer_status = 'Deposit transferred'
                block_reason = ''
        elif acceptance_date is None:
            transfer_status = 'Awaiting offer acceptance date'
            block_reason = (
                'Record the offer acceptance date before transferring the buyer deposit.'
            )
        elif acceptance_date > today:
            transfer_status = 'Acceptance date review required'
            block_reason = 'The offer acceptance date cannot be in the future.'
        elif figures['cleared_buyer_deposit_cents'] <= 0:
            transfer_status = 'Buyer deposit has not cleared'
            block_reason = 'Buyer deposit has not cleared.'
        elif listing_outstanding <= 0:
            transfer_status = 'No transferable buyer deposit remains'
            block_reason = 'No transferable buyer deposit remains.'
        elif not listing_recipients and not seller_lawyer_recipients:
            transfer_status = 'Recipient required'
            block_reason = ''
        else:
            transfer_status = (
                'Overdue — transfer required' if overdue_days
                else 'Ready to transfer'
            )
            block_reason = (
                'Available buyer deposit for transfer: '
                f'{_plain_money(listing_outstanding)}.'
            )
    deposit_transferred = bool(
        deposit_transfer_available
        and listing_paid > 0
        and listing_outstanding <= 0
        and pending_clearance <= 0
    )
    base_transfer_conditions = bool(
        deposit_transfer_available
        and acceptance_date is not None
        and acceptance_date <= today
        and figures['cleared_buyer_deposit_cents'] > 0
        and listing_outstanding > 0
    )
    listing_brokerage_ready = bool(
        base_transfer_conditions and listing_recipients
    )
    seller_lawyer_ready = bool(
        base_transfer_conditions and seller_lawyer_recipients
    )
    listing_ready = bool(
        base_transfer_conditions
        and (listing_recipients or seller_lawyer_recipients)
    )
    agent_paid = file.agent_payouts.filter(kind='payout').exists()
    return {
        'workflow_kind': workflow_kind,
        'listing_transfer_eligible': eligible,
        'deposit_transfer_available': deposit_transfer_available,
        'deposit_transferred': deposit_transferred,
        'listing_transfer_ready': listing_ready,
        'listing_brokerage_ready': listing_brokerage_ready,
        'seller_lawyer_ready': seller_lawyer_ready,
        'deposit_held_cents': held_cents,
        'total_buyer_deposit_cents': figures['total_buyer_deposit_cents'],
        'cleared_cents': cleared_cents,
        'cleared_buyer_deposit_cents': figures['cleared_buyer_deposit_cents'],
        'pending_clearance_cents': pending_clearance,
        'listing_transfer_outstanding_cents': listing_outstanding,
        'listing_transfer_remaining_cents': listing_outstanding,
        'remaining_transferable_cents': unsettled,
        'listing_transfer_deadline': deadline,
        'listing_transfer_deadline_basis': deadline_basis,
        'listing_transfer_deadline_original': deadline_original,
        'listing_transfer_overdue_days': overdue_days,
        'acceptance_date': acceptance_date,
        'authorized_listing_brokerage': authorized_brokerage,
        'listing_brokerage_authorized_name': authorized_brokerage,
        'authorized_seller_lawyer': authorized_seller_lawyer,
        'listing_brokerage_recipients': listing_recipients,
        'seller_lawyer_recipients': seller_lawyer_recipients,
        'buyer_transfer_recipients': {
            'listing_brokerage': listing_recipients,
            'seller_lawyer': seller_lawyer_recipients,
        },
        'listing_brokerage_missing_message': listing_missing_message,
        'seller_lawyer_missing_message': seller_lawyer_missing_message,
        'listing_transfer_block_reason': block_reason,
        'listing_transfer_status': transfer_status,
        'listing_paid_cents': listing_paid,
        'transferred_cents': listing_paid,
        'refund_paid_cents': refund_paid,
        'refund_outstanding_cents': refund_outstanding,
        'commission_expected_cents': (
            commission_collection['expected_cents']
            if workflow_kind == WORKFLOW_BUYER_RESALE else expected
        ),
        'commission_received_cents': commission_received,
        'commission_outstanding_cents': commission_collection['outstanding_cents'],
        'other_non_trust_receipts_cents': other_non_trust_receipts,
        'commission_collection_date': commission_collection['collection_date'],
        'commission_collection_status': commission_collection['status'],
        'commission_collection_complete': commission_collection['collection_complete'],
        'has_eligible_commission_receipt': commission_collection['has_eligible_receipt'],
        'agent_payment_status': 'Paid' if agent_paid else 'Pending / not recorded',
        'has_non_trust_receipt': bool(file.non_trust_receipts.exists()),
    }


def _guided_trust_action(
    tone, title, detail, *, action_label='', action_url='',
    action_modal=False, show_acceptance_link=True,
):
    return {
        'tone': tone,
        'title': title,
        'detail': detail,
        'action_label': action_label,
        'action_url': action_url,
        'action_modal': action_modal,
        'show_acceptance_link': show_acceptance_link,
    }


def _billing_next_action(file, detail='Complete the saved Billing figures before settlement.'):
    """One clear next action for a file whose Billing is incomplete."""
    if not billing_accessible(file):
        if file.status == 'pending' and file.review_status == 'approved':
            return _guided_trust_action(
                'warn', 'Finalize for billing.',
                'Finalize the file to open Billing.',
                action_label='Finalize for Billing',
                action_url='?tab=details',
                show_acceptance_link=False,
            )
        return _guided_trust_action(
            'warn', 'Complete billing.',
            'Finish file review and finalization before Billing.',
            action_label='Open Details',
            action_url='?tab=details',
            show_acceptance_link=False,
        )
    return _guided_trust_action(
        'warn', 'Complete billing.', detail,
        action_label='Edit Billing',
        action_url=reverse('billing_edit', kwargs={'pk': file.pk}),
        show_acceptance_link=False,
    )


def _payout_ready_guidance(file, payout_preview, broker_payout_approval,
                           completion_blockers, posted_agent_payouts):
    """Next action from the existing authoritative payout and closing gates."""
    from transactions.deal_sheet import payout_approval_state
    from transactions.operations import file_completion_blockers, payout_push_preview

    payout_recorded = bool(
        any(payout.kind == 'payout' for payout in (posted_agent_payouts or []))
        if posted_agent_payouts is not None
        else file.agent_payouts.filter(kind='payout').exists()
    )
    preview = payout_preview
    if preview is None:
        preview = payout_push_preview(file)
    if not payout_recorded:
        approval = broker_payout_approval
        if approval is None:
            approval = payout_approval_state(file)
        blockers = list(preview.get('blockers') or [])
        if blockers:
            joined = ' '.join(blockers).lower()
            if ('review must be approved' in joined
                    or 'finalize the file' in joined):
                return _billing_next_action(file, 'Finalize the file before agent payout.')
            if 'billing' in joined or 'allocation' in joined:
                return _billing_next_action(file, 'Complete the saved Billing figures before agent payout.')
            if 'commission' in joined and (
                'collect' in joined or 'received into brokerage' in joined
            ):
                return _guided_trust_action(
                    'warn', 'Buyer commission outstanding', blockers[0],
                    action_label='Open Billing',
                    action_url='?tab=billing#buyer-commission-summary',
                    show_acceptance_link=False,
                )
            if 'outside brokerage' in joined:
                return _guided_trust_action(
                    'warn', 'Pay outside brokerage', blockers[0],
                    action_label='Open Trust', action_url='?tab=trust',
                    show_acceptance_link=False,
                )
            if 'trust' in joined or 'transfer' in joined:
                return _guided_trust_action(
                    'warn', 'Complete trust transfer', blockers[0],
                    action_label='Open Trust', action_url='?tab=trust',
                    show_acceptance_link=False,
                )
            return _guided_trust_action(
                'warn', 'Outstanding payout requirements', blockers[0],
                action_label='Open Billing',
                action_url='?tab=billing#payout-closing',
                show_acceptance_link=False,
            )
        if not approval.get('approved'):
            return _guided_trust_action(
                'warn', 'Waiting for broker approval',
                'Broker approval is required before agent payout.',
                action_label='Open Billing',
                action_url='?tab=billing#payout-closing',
                show_acceptance_link=False,
            )
        if preview.get('can_push') and preview.get('rows'):
            return _guided_trust_action(
                'success', 'Ready for agent payout',
                'Record the office-confirmed agent payout from chequing.',
                action_label='Record payout',
                action_url=reverse('file_payout_push', kwargs={'pk': file.pk}),
                show_acceptance_link=False,
            )
        return _guided_trust_action(
            'warn', 'Outstanding payout requirements',
            'Resolve the outstanding payout requirements before agent payout.',
            action_label='Open Billing',
            action_url='?tab=billing#payout-closing',
            show_acceptance_link=False,
        )

    rows = preview.get('rows') or []
    expected_total_cents = sum(
        row.get('net_payout_cents') or 0 for row in rows
    )
    posted_rows = (
        posted_agent_payouts
        if posted_agent_payouts is not None
        else list(file.agent_payouts.all())
    )
    posted_total_cents = sum(
        payout.net_payout_cents or 0 for payout in posted_rows
    )
    remaining_payout_cents = max(0, expected_total_cents - posted_total_cents)
    if remaining_payout_cents > 0:
        return _guided_trust_action(
            'warn', 'Remaining payout payable',
            f'{_plain_money(remaining_payout_cents)} remains payable to the agent.',
            action_label='Open Billing',
            action_url='?tab=billing#payout-closing',
            show_acceptance_link=False,
        )
    completion = completion_blockers
    if completion is None:
        completion = file_completion_blockers(file)
    if file.is_completed:
        return _guided_trust_action(
            'success', 'Agent payout recorded — file closed',
            'All trust, payout and closing requirements are complete.',
            show_acceptance_link=False,
        )
    if not completion:
        return _guided_trust_action(
            'success', 'Agent payout recorded — ready to close',
            'All payout and closing requirements are complete.',
            action_label='Open Billing',
            action_url='?tab=billing#payout-closing',
            show_acceptance_link=False,
        )
    first_blocker = completion[0]
    if any(
        'trust balance' in blocker.lower()
        or 'cleared funds' in blocker.lower()
        for blocker in completion
    ):
        from transactions.services import trust_current_balance_cents
        trust_balance_cents = trust_current_balance_cents(file)
        if trust_balance_cents > 0:
            detail = (
                'Resolve the remaining trust balance of '
                f'{_plain_money(trust_balance_cents)} before closing.'
            )
        elif trust_balance_cents < 0:
            detail = (
                'Resolve the overdrawn trust balance of '
                f'{_plain_money(abs(trust_balance_cents))} before closing.'
            )
        else:
            detail = 'Current Trust must be $0.00 before closing.'
        return _guided_trust_action(
            'warn', 'Agent payout recorded', detail,
            show_acceptance_link=False,
        )
    return _guided_trust_action(
        'warn', 'Agent payout recorded — closing items remain', first_blocker,
        action_label='Open Billing',
        action_url='?tab=billing#payout-closing',
        show_acceptance_link=False,
    )


def _guided_trust_next_action(file, profile, trust_rows, current_cents,
                              cleared_cents, payout_summary, buyer_summary,
                              financial_shortfall=None, payout_preview=None,
                              broker_payout_approval=None,
                              completion_blockers=None,
                              posted_agent_payouts=None,
                              clear_trust_account=None):
    shortfall = financial_shortfall or {}
    if shortfall.get('shortfall_cents', 0) > 0:
        return {
            'tone': 'danger',
            'title': 'Urgent NSF shortfall',
            'detail': (
                f"Available cleared funds are short by "
                f"{_plain_money(shortfall['shortfall_cents'])}. "
                f"Current Trust is {_plain_money(shortfall['posted_balance_cents'])}; "
                f"available cleared funds are "
                f"{_plain_money(shortfall['cleared_available_cents'])}. "
                + (f"Current Trust includes {_plain_money(shortfall['pending_clearance_cents'])} "
                   'awaiting bank clearance. ' if shortfall.get('pending_clearance_cents') else '')
                + 'This file is on financial hold. Ordinary payments are blocked '
                'until the shortfall is resolved and reviewed.'
            ),
        }
    if shortfall.get('resolved_pending_review'):
        return {
            'tone': 'warn',
            'title': 'Financial shortfall resolved — review required',
            'detail': (
                'Financial shortfall resolved. Administrator review is required before '
                'releasing the hold. Record the reason for release.'
            ),
        }
    if profile is not None and profile.status == 'on_hold':
        hold_text = (profile.hold_reason or '').lower()
        if 'nsf' in hold_text or 'shortfall' in hold_text:
            return {'tone': 'danger', 'title': 'Urgent NSF shortfall',
                    'detail': profile.hold_reason
                    or 'The returned deposit created a shortfall. Resolve it before any ordinary payout.'}
        return {'tone': 'danger', 'title': 'Trust file on hold',
                'detail': profile.hold_reason or 'Release the hold with a documented reason before ordinary payouts.'}
    if file.status == 'cancelled':
        if current_cents != 0:
            return {'tone': 'warn', 'title': 'Return remaining trust funds',
                    'detail': 'Record the authorized refund/return to the original depositor or approved recipient.'}
        return {'tone': 'success', 'title': 'Trust returned — ledger is zero',
                'detail': 'Required cancellation documentation can be reviewed before closing.'}
    if cleared_cents < 0:
        return {'tone': 'danger', 'title': 'Available cleared funds shortfall',
                'detail': f'Available cleared funds are {_plain_money(cleared_cents)}. '
                          'Resolve the cleared-funds shortfall before any ordinary payment.'}
    workflow_kind = transaction_workflow(file)
    if workflow_kind == WORKFLOW_BUYER_RESALE:
        if not trust_rows and not buyer_summary['has_eligible_commission_receipt']:
            if (buyer_summary['commission_expected_cents'] > 0
                    and buyer_summary['commission_outstanding_cents'] > 0):
                return _guided_trust_action(
                    'info', 'Buyer commission outstanding',
                    f"{_plain_money(buyer_summary['commission_outstanding_cents'])} remains to be collected.",
                    action_label='Record buyer commission',
                    action_url='?tab=trust&commission=1',
                    action_modal=True,
                    show_acceptance_link=False,
                )
            return _guided_trust_action(
                'info', 'Record buyer deposit or commission receipt',
                'Record any buyer trust deposit or buyer commission received.',
                action_label='Add Deposit',
                action_url='?tab=trust&deposit=add',
                action_modal=True,
                show_acceptance_link=False,
            )
        transfer_eligible = buyer_summary['listing_transfer_eligible']
        listing_outstanding = buyer_summary['listing_transfer_outstanding_cents']
        pending_clearance = buyer_summary['pending_clearance_cents']
        if (transfer_eligible and buyer_summary['refund_outstanding_cents'] == 0
                and listing_outstanding > 0):
            if buyer_summary['acceptance_date'] is None:
                return _guided_trust_action(
                    'warn', 'Record the offer acceptance date',
                    'Record the offer acceptance date before transferring the buyer deposit.',
                    action_label='Edit offer acceptance date',
                    action_url='?tab=trust&acceptance=1',
                    action_modal=True,
                    show_acceptance_link=False,
                )
            if (not buyer_summary.get('listing_brokerage_ready')
                    and not buyer_summary.get('seller_lawyer_ready')):
                missing_detail = ' '.join(
                    item for item in (
                        buyer_summary.get('listing_brokerage_missing_message'),
                        buyer_summary.get('seller_lawyer_missing_message'),
                    ) if item
                ) or "Please add the Listing Brokerage or the Seller's Lawyer in Contacts."
                return _guided_trust_action(
                    'warn', 'Add a transfer recipient', missing_detail,
                    action_label='Open Contacts',
                    action_url='?tab=contacts',
                    show_acceptance_link=False,
                )
            if buyer_summary['listing_transfer_overdue_days'] > 0:
                return _guided_trust_action(
                    'danger', 'Deposit transfer overdue',
                    f"Deadline was {buyer_summary['listing_transfer_deadline']:%b} "
                    f"{buyer_summary['listing_transfer_deadline'].day}, "
                    f"{buyer_summary['listing_transfer_deadline'].year}. "
                    'Record the actual transfer date and explanation for review.',
                    action_label='Transfer Deposit',
                    action_url='?tab=trust&payout=add&purpose=transfer',
                    action_modal=True,
                    show_acceptance_link=False,
                )
            return _guided_trust_action(
                'warn', 'Transfer deposit',
                f'{_plain_money(listing_outstanding)} is available to transfer.',
                action_label='Transfer Deposit',
                action_url='?tab=trust&payout=add&purpose=transfer',
                action_modal=True,
                show_acceptance_link=False,
            )
        if buyer_summary['refund_outstanding_cents'] > 0:
            return _guided_trust_action(
                'warn', 'Record authorized buyer deposit refund',
                buyer_summary['listing_transfer_block_reason']
                or 'Return cleared funds to the original depositor / approved recipient.',
                action_label='Record Refund',
                action_url='?tab=trust&payout=add',
                action_modal=True,
                show_acceptance_link=False,
            )
        if pending_clearance > 0:
            return _guided_trust_action(
                'warn', 'Waiting for bank clearance',
                f'{_plain_money(pending_clearance)} is awaiting bank clearance.',
                show_acceptance_link=False,
            )
        if (buyer_summary['commission_expected_cents'] > 0
                and buyer_summary['commission_outstanding_cents'] > 0):
            return _guided_trust_action(
                'info', 'Buyer commission outstanding',
                f"{_plain_money(buyer_summary['commission_outstanding_cents'])} remains to be collected.",
                action_label='Record buyer commission',
                action_url='?tab=trust&commission=1',
                action_modal=True,
                show_acceptance_link=False,
            )
        return _payout_ready_guidance(
            file, payout_preview, broker_payout_approval,
            completion_blockers, posted_agent_payouts,
        )
    if workflow_kind == WORKFLOW_BUYER_NEW_HOME:
        if not payout_summary.get('complete'):
            return _billing_next_action(
                file, 'Complete the saved Billing commission before clearing trust.',
            )
        if payout_summary.get('stale_reason'):
            return _guided_trust_action(
                'warn', 'Payout flagged for review',
                payout_summary['stale_reason'] + ' Correct the changed figures, then recalculate.',
                action_label='Review payout',
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        received_cents = payout_summary.get('received_cents') or 0
        outstanding_cents = payout_summary.get('outstanding_commission_cents')
        if outstanding_cents is None:
            outstanding_cents = max(
                0,
                (payout_summary.get('expected_cents') or 0) - received_cents,
            )
        pending_clearance = payout_summary.get('builder_commission_pending_clearance_cents') or 0
        if outstanding_cents > 0 and not payout_summary.get('started'):
            return _guided_trust_action(
                'warn',
                f'Waiting for {_plain_money(outstanding_cents)} from the builder',
                'Record the remaining builder commission.',
                action_label='Add Balance',
                action_url='?tab=trust&balance=add',
                action_modal=True,
                show_acceptance_link=False,
            )
        if (not payout_summary.get('started')
                and payout_summary.get('status') == 'excess'):
            return _guided_trust_action(
                'warn',
                f"Pay {_plain_money(payout_summary.get('excess_cents') or 0)} to the builder's lawyer",
                'Confirm authorization before returning the excess. This prompt is not a legal determination.',
                action_label='Review builder settlement',
                action_url='#builder-settlement-controls',
                show_acceptance_link=False,
            )
        outside_remaining = payout_summary.get('outside_remaining_cents') or 0
        outside_required = payout_summary.get('outside_required_cents') or 0
        if outside_remaining > 0 or (
            not payout_summary.get('started') and outside_required > 0
        ):
            amount = outside_remaining if payout_summary.get('started') else outside_required
            return _guided_trust_action(
                'warn', 'Pay outside brokerage',
                f'{_plain_money(amount)} remains payable to the outside brokerage.',
                action_label='Review builder settlement',
                action_url='#builder-settlement-controls',
                show_acceptance_link=False,
            )
        if (
            (payout_summary.get('eligible_commission_remaining_cents') or 0) <= 0
            and (payout_summary.get('transferred_to_chequing_cents') or 0) > 0
        ):
            return _payout_ready_guidance(
                file, payout_preview, broker_payout_approval,
                completion_blockers, posted_agent_payouts,
            )
        clear_state = clear_trust_account
        if clear_state is None:
            from billing.services import clear_trust_account_state
            clear_state = clear_trust_account_state(file)
        if clear_state.get('can_clear'):
            transferable = clear_state.get('eligible_transfer_cents') or 0
            return _guided_trust_action(
                'success', 'Ready to transfer to chequing',
                f'{_plain_money(transferable)} is available to transfer.',
                action_label='Clear Your Trust Account',
                action_url='?tab=billing&clear_trust=1',
                show_acceptance_link=False,
            )
        if pending_clearance > 0:
            return _guided_trust_action(
                'warn', 'Waiting for bank clearance',
                f'{_plain_money(pending_clearance)} is awaiting bank clearance.',
                show_acceptance_link=False,
            )
        if clear_state.get('reason'):
            return _guided_trust_action(
                'warn', 'Resolve trust before transfer',
                clear_state['reason'],
                action_label='Open Billing',
                action_url='?tab=billing#clear-trust-account',
                show_acceptance_link=False,
            )
        if current_cents <= 0 and (
            (payout_summary.get('transferred_to_chequing_cents') or 0) > 0
            or payout_summary.get('started')
        ):
            return _payout_ready_guidance(
                file, payout_preview, broker_payout_approval,
                completion_blockers, posted_agent_payouts,
            )
        return _guided_trust_action(
            'info', 'Review outstanding trust items',
            'Resolve any remaining trust items before closing.',
            show_acceptance_link=False,
        )
    if not trust_rows:
        if workflow_kind in NEW_HOME_WORKFLOWS and not (
            profile is not None and profile.initial_deposit_held_by_builder
        ):
            return _guided_trust_action(
                'info', 'Record initial deposit', '',
                action_label='Add Deposit', action_url='?tab=trust&deposit=add',
                action_modal=True, show_acceptance_link=False,
            )
        if profile is not None and profile.initial_deposit_held_by_builder:
            return _guided_trust_action(
                'info', 'Initial deposit held by builder',
                'Builder-held funds are excluded from brokerage trust.',
                show_acceptance_link=False,
            )
        return _guided_trust_action(
            'info', 'Record initial deposit', '',
            action_label='Add Deposit', action_url='?tab=trust&deposit=add',
            action_modal=True, show_acceptance_link=False,
        )
    if cleared_cents < current_cents:
        return _guided_trust_action(
            'warn', 'Waiting for bank clearance',
            f'{_plain_money(max(0, current_cents - cleared_cents))} is awaiting bank clearance.',
            show_acceptance_link=False,
        )
    if payout_summary.get('applies'):
        if not payout_summary['complete']:
            return _billing_next_action(
                file, 'Complete the saved Billing commission before settlement.',
            )
        if payout_summary.get('stale_reason'):
            return _guided_trust_action(
                'warn', 'Payout flagged for review',
                payout_summary['stale_reason'] + ' Correct the changed figures, then recalculate.',
                action_label='Review payout',
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        if payout_summary['waiting_cheque']:
            cheque = payout_summary['waiting_cheque']
            return _guided_trust_action(
                'warn', 'Waiting for cheque deposit',
                f'Confirm when {cheque.paid_to} deposits the cheque.',
                action_label='View cheque', action_url=f'?tab=trust#trust-row-payout-{cheque.pk}',
                show_acceptance_link=False,
            )
        if not payout_summary['started'] and payout_summary['status'] == 'shortfall':
            shortfall_money = _plain_money(payout_summary['shortfall_cents'])
            return _guided_trust_action(
                'warn', f'Waiting for {shortfall_money}',
                'Record the additional trust received.',
                action_label='Add Balance', action_url='?tab=trust&balance=add',
                action_modal=True, show_acceptance_link=False,
            )
        if not payout_summary['started'] and payout_summary['status'] == 'excess':
            recipient = "builder's lawyer" if file.deal_type in {'new_home', 'shay_homes'} else "seller's lawyer"
            payment_label = (
                "Record Builder's Lawyer Payment"
                if file.deal_type in {'new_home', 'shay_homes'}
                else "Record Seller's Lawyer Payment"
            )
            return _guided_trust_action(
                'warn',
                f"Pay {_plain_money(payout_summary['excess_cents'])} to the {recipient}",
                'Confirm authorization before recording payment. This prompt is not a legal determination.',
                action_label=payment_label,
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        if not payout_summary['started'] and payout_summary['can_start']:
            outside_required = payout_summary.get('outside_required_cents') or 0
            if outside_required > 0:
                return _guided_trust_action(
                    'warn',
                    f'Pay {_plain_money(outside_required)} to the outside brokerage',
                    'Begin payout, then record the outside brokerage payment.',
                    action_label='Begin Payout',
                    action_url='?tab=trust#commission-payout',
                    show_acceptance_link=False,
                )
            return _guided_trust_action(
                'success', 'Ready for payout review — begin payout',
                'Trust is matched and cleared. Begin payout to continue.',
                action_label='Begin Payout',
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        if payout_summary['started'] and payout_summary['outside_remaining_cents'] > 0:
            return _guided_trust_action(
                'warn',
                f"Pay {_plain_money(payout_summary['outside_remaining_cents'])} to the outside brokerage",
                'Record the outside brokerage payment.',
                action_label='Record Outside Brokerage Payment',
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        if payout_summary['started'] and payout_summary['current_cents'] > 0:
            return _guided_trust_action(
                'info', 'Transfer remaining balance to chequing',
                'Ready to transfer to chequing.',
                action_label='Record Transfer',
                action_url='?tab=trust#commission-payout',
                show_acceptance_link=False,
            )
        return _payout_ready_guidance(
            file, payout_preview, broker_payout_approval,
            completion_blockers, posted_agent_payouts,
        )
    if current_cents == 0:
        return _guided_trust_action(
            'success', 'Ready to complete',
            'Trust ledger is zero. Confirm agent payout and file completion requirements.',
            action_label='Open Billing', action_url='?tab=billing#payout-closing',
            show_acceptance_link=False,
        )
    return _guided_trust_action(
        'info', 'Review outstanding trust items',
        'Settle any remaining authorized trust transaction before closing.',
        show_acceptance_link=False,
    )


def _trust_form_is_late(form):
    """Whether the existing late-date rule applies to the bound deposit/balance."""
    if form is None:
        return False
    from transactions.trust_workflow import is_late_deposit_values
    prefix = form.add_prefix('')
    if form.is_bound:
        received_raw = (form.data.get(f'{prefix}date_received') or '').strip()
        deposited_raw = (form.data.get(f'{prefix}date_deposited') or '').strip()
        received = parse_date(received_raw) if received_raw else None
        deposited = parse_date(deposited_raw) if deposited_raw else None
    else:
        instance = getattr(form, 'instance', None)
        if instance is None or not getattr(instance, 'pk', None):
            return False
        received = instance.date_received
        deposited = instance.date_deposited
    return is_late_deposit_values(received, deposited)


def _detail_context(request, file, read_only):
    workflow_kind = transaction_workflow(file)
    is_buyer_new_home = workflow_kind == WORKFLOW_BUYER_NEW_HOME
    is_buyer_resale = workflow_kind == WORKFLOW_BUYER_RESALE
    is_simplified_buyer_trust = is_buyer_resale or is_buyer_new_home
    sides = billing_sides_summary(file)
    billing_open = billing_accessible(file)
    is_void = file.status == 'void'
    is_cancelled = file.status == 'cancelled'
    billing_visible = billing_open or (
        (is_cancelled or file.status == 'sold') and file.review_status == 'approved'
    )
    financial_state = financial_action_state(file)
    billing_terms_open = bool(not read_only and financial_state['billing_terms_open'])
    collection_open = bool(not read_only and financial_state['collection_open'])
    tab = request.GET.get('tab', 'details')
    if tab == 'billing' and billing_terms_open:
        for name, data in sides.items():
            data['commission_form'] = BillingSideForm(
                instance=data['side'], prefix=name, file=file, side=name,
                represented=data['represented'], commission_only=True,
            )
    # New client instruction: Trust tab and trust data are admin-only.
    trust_visible = (not read_only) and not is_void
    if is_void and tab != 'history':
        tab = 'details'
    if tab == 'history' and read_only:
        tab = 'details'
    if tab in HIDDEN_WORKSPACE_TABS and (
        not settings.PORTAL_SHOW_WORKSPACE_TABS or tab == 'signing'
    ):
        tab = 'details'
    if tab == 'trust' and not trust_visible:
        tab = 'details'
    if tab == 'billing' and not billing_visible:
        tab = 'details'
        messages.info(request, 'Billing opens after this file is finalized.')
    review_comments = list(
        file.review_comments.select_related('author__agent_profile', 'resolved_by').all()
    )
    internal_comments = (
        [] if read_only else list(
            file.internal_comments.select_related('author').order_by('created_at', 'pk')
        )
    )
    legacy_internal_note = '' if read_only else (file.comments or '').strip()
    submission_actions = list(
        file.agent_actions.filter(action__in=['submitted', 'resubmitted'])
        .select_related('actor').order_by('created_at', 'pk')
    )
    links = list(file.file_contacts.select_related('contact').all())
    header_parties = [link for link in links if link.role in ('buyer', 'seller')]
    if read_only and header_parties:
        people = CrmContact.objects.filter(
            Q(pk=file.primary_crm_contact_id) | Q(pk__in=file.crm_links.values('contact_id')),
            agent__user=request.user, archived_at=None, voided_at=None,
        )
        private_ids = dict(people.values_list('linked_contact_id', 'pk'))
        for link in header_parties:
            link.own_crm_id = private_ids.get(link.contact_id)

    numbered = {}
    counters = {}
    for link in sorted(links, key=lambda item: item.pk):
        if link.role in {'buyer', 'seller'}:
            counters[link.role] = counters.get(link.role, 0) + 1
            numbered[link.pk] = f'{link.get_role_display()} — {counters[link.role]}'
        else:
            numbered[link.pk] = link.get_role_display()
    role_order = {
        'buyer': 0, 'seller': 1, 'office_buyer': 2, 'office_seller': 3,
        'dual': 4, 'lawyer_buyer': 5, 'lawyer_seller': 6, 'lawyer_dual': 7,
        'lawyer_builder': 8, 'opposite_brokerage': 9, 'builder': 10,
    }
    links.sort(key=lambda item: (role_order.get(item.role, 99), item.pk))
    for link in links:
        link.role_label = numbered[link.pk]

    deduction_edit_raw = request.GET.get('deduction_edit') or ''
    deduction_editing_agent_id = None
    deduction_form = None
    if not read_only and deduction_edit_raw.isdigit():
        deduction_editing_agent_id = int(deduction_edit_raw)
        existing = FileMonthlyDueDeduction.objects.filter(
            file=file, agent_id=deduction_editing_agent_id,
        ).first()
        initial = {}
        if existing is not None:
            initial = {
                'amount': from_cents(existing.amount_cents),
                'comment': existing.comment,
            }
        deduction_form = MonthlyDueDeductionForm(initial=initial)

    void_form = None
    void_editing = False
    cancel_form = None
    cancel_editing = False
    if (
        not read_only and file.review_status == 'approved'
        and file.status in {'pending', 'active', 'sold'}
    ):
        if request.GET.get('void') == '1':
            void_form = FileStatusReasonForm()
            void_editing = True
        if request.GET.get('cancel') == '1':
            cancel_form = FileStatusReasonForm()
            cancel_editing = True

    trust_rows = trust_transactions(file)
    trust_current_cents = trust_rows[-1]['balance_cents'] if trust_rows else 0
    try:
        trust_profile = file.trust_profile
    except TrustFileProfile.DoesNotExist:
        trust_profile = TrustFileProfile(
            file=file, side=file.representation,
            deal_type=file.deal_type or 'resale',
            initial_deposit_held_by_builder=(
                (file.deal_type or 'resale') == 'shay_homes'
                and file.representation in {'seller', 'dual'}
            ),
        )
    trust_cleared_available_cents = cleared_available_cents(file)
    trust_paid_out_cents = sum(
        abs(payout.amount_cents) for payout in file.trust_payouts.all()
        if payout.is_posted
    )
    trust_deposits_received_cents = sum(
        entry.amount_cents for entry in file.trust_deposits.all()
        if entry.is_posted and entry.amount_cents > 0
    ) + sum(
        entry.amount_cents for entry in file.trust_balance_payments.all()
        if entry.is_posted and entry.amount_cents > 0
    )
    billing_totals = billing_totals_summary(file, sides)
    billing_gaps = billing_completion_messages(file, billing_totals)
    buyer_summary = _buyer_trust_summary(file, billing_totals)
    can_manage_receipts = not read_only and chequing_receipts_editable(file)
    non_trust_form = None
    if can_manage_receipts and request.GET.get('commission') == '1':
        if 'receipt' in request.GET:
            receipt_id = request.GET['receipt']
            if not receipt_id.isdecimal() or len(receipt_id) > 18:
                raise Http404
            receipt = get_object_or_404(NonTrustReceipt, file=file, pk=receipt_id)
            non_trust_form = NonTrustReceiptForm(receipt=receipt)
        else:
            brokerages = list(file.file_contacts.filter(role='opposite_brokerage')[:2])
            payer = brokerages[0].snapshot_company if len(brokerages) == 1 else ''
            non_trust_form = NonTrustReceiptForm(initial={'payer': payer})
    deposits = list(file.trust_deposits.all())
    balance_payments = list(file.trust_balance_payments.all())
    payouts = list(file.trust_payouts.all())
    outside = OutsideBrokeragePayment.objects.filter(file=file).first()
    imported_deposit = next((item for item in deposits if item.legacy_imported), None)

    deposit_raw = (request.GET.get('deposit') or '').strip()
    correction_raw = (request.GET.get('correct_deposit') or '').strip()
    balance_raw = (request.GET.get('balance') or '').strip()
    payout_raw = (request.GET.get('payout') or '').strip()
    payout_transfer_mode = False
    payout_transfer_purpose = ''
    payout_form_purpose = 'deposit_refund'
    buyer_transfer_recipients = buyer_summary.get('buyer_transfer_recipients') or {
        'listing_brokerage': [], 'seller_lawyer': [],
    }
    transfer_purpose_values = {'listing_brokerage', 'seller_lawyer'}
    requested_payout_purpose = (
        request.POST.get('payment_type')
        if request.method == 'POST'
        else request.GET.get('purpose')
    ) or ''
    requested_payout_purpose = requested_payout_purpose.strip()
    if requested_payout_purpose in {'deposit_refund', 'trust_return'}:
        payout_form_purpose = requested_payout_purpose
    deposit_form = None
    deposit_editing = ''
    balance_form = None
    balance_editing = ''
    payout_form = None
    payout_editing = ''
    if not read_only and deposit_raw:
        if deposit_raw == 'add':
            deposit_form = TrustDepositForm()
            deposit_editing = 'add'
        elif deposit_raw.isdigit():
            existing = next((item for item in deposits if item.pk == int(deposit_raw)), None)
            if existing is not None and not existing.is_posted:
                deposit_form = TrustDepositForm(instance=existing)
                deposit_editing = str(existing.pk)
    elif not read_only and correction_raw.isdigit() and not file.is_completed:
        existing = next((item for item in deposits if item.pk == int(correction_raw)), None)
        if existing and existing.can_correct_deposit:
            deposit_form = PostedDepositForm(deposit=existing)
            deposit_editing = str(existing.pk)
    if not read_only and balance_raw:
        if balance_raw == 'add':
            balance_initial = {}
            if resale_settlement(file):
                summary = commission_payout_summary(file)
                if not summary['started'] and summary['status'] == 'shortfall':
                    balance_initial['amount'] = from_cents(summary['shortfall_cents'])
            if is_buyer_new_home:
                new_home_summary = commission_payout_summary(file)
                outstanding = new_home_summary.get('outstanding_commission_cents')
                if outstanding is None:
                    outstanding = max(
                        0,
                        (new_home_summary.get('expected_cents') or 0)
                        - (new_home_summary.get('received_cents') or 0),
                    )
                if outstanding > 0:
                    balance_initial['amount'] = from_cents(outstanding)
            balance_form = TrustBalancePaymentForm(
                initial=balance_initial, transaction_file=file,
            )
            balance_editing = 'add'
        elif balance_raw.isdigit():
            existing = next((item for item in balance_payments if item.pk == int(balance_raw)), None)
            if existing is not None and not existing.is_posted:
                balance_form = TrustBalancePaymentForm(
                    instance=existing, transaction_file=file,
                )
                balance_editing = str(existing.pk)
    if not read_only and payout_raw:
        if payout_raw == 'add':
            payout_initial = {}
            if buyer_summary.get('deposit_transfer_available') and (
                requested_payout_purpose == 'transfer'
                or requested_payout_purpose in transfer_purpose_values
            ):
                payout_transfer_mode = True
                if requested_payout_purpose in transfer_purpose_values:
                    destination = requested_payout_purpose
                elif buyer_transfer_recipients.get('listing_brokerage'):
                    destination = 'listing_brokerage'
                elif buyer_transfer_recipients.get('seller_lawyer'):
                    destination = 'seller_lawyer'
                else:
                    destination = 'listing_brokerage'
                payout_transfer_purpose = destination
                recipients = buyer_transfer_recipients.get(destination) or []
                if recipients:
                    payout_initial['paid_to'] = recipients[0]
                remaining = buyer_summary.get('listing_transfer_outstanding_cents') or 0
                if remaining > 0:
                    payout_initial['amount'] = from_cents(remaining)
            payout_form = TrustPayoutForm(initial=payout_initial)
            payout_editing = 'add'
        elif payout_raw.isdigit():
            existing = next((item for item in payouts if item.pk == int(payout_raw)), None)
            if existing is not None and not existing.is_posted:
                payout_form = TrustPayoutForm(instance=existing)
                payout_editing = str(existing.pk)
                payout_form_purpose = (
                    existing.payment_type
                    if existing.payment_type in {'deposit_refund', 'trust_return'}
                    else payout_form_purpose
                )
                if (
                    buyer_summary.get('deposit_transfer_available')
                    and existing.payment_type in transfer_purpose_values
                ):
                    payout_transfer_mode = True
                    payout_transfer_purpose = existing.payment_type
    if (
        not read_only
        and not payout_transfer_mode
        and request.method == 'POST'
        and buyer_summary.get('deposit_transfer_available')
        and requested_payout_purpose in transfer_purpose_values
    ):
        payout_transfer_mode = True
        payout_transfer_purpose = requested_payout_purpose

    if payout_form is not None and payout_transfer_mode:
        payout_form.configure_deposit_transfer()

    return_trust_form = None
    return_trust_editing = False
    if (
        not read_only and is_cancelled
        and request.GET.get('return_trust') == '1'
    ):
        initial = {}
        if trust_current_cents > 0:
            initial['amount'] = from_cents(trust_current_cents)
        return_trust_form = TrustPayoutForm(initial=initial)
        return_trust_editing = True

    outside_editing = (
        not read_only and request.GET.get('outside') == '1'
    )
    outside_form = (
        OutsideBrokerageForm(instance=outside, transaction_file=file)
        if outside_editing else None
    )
    payout_records = [
        {
            'agent': record.agent.full_name,
            'final_pay_cents': record.final_pay_cents,
        }
        for record in file.commission_records.select_related('agent').all()
    ]

    payout_summary = commission_payout_summary(file)
    billing_is_draft = billing_is_draft_state(
        file, payout_summary=payout_summary, buyer_summary=buyer_summary,
    )
    paid_to_rows = []
    for side_name in ('buyer', 'seller'):
        side_data = sides.get(side_name, {})
        side_values = side_data.get('values', {})
        paid_to_rows.append({
            'side': side_name,
            'side_label': 'Buyer side' if side_name == 'buyer' else 'Seller side',
            'brokerage_name': side_data.get('brokerage_name') or 'Unknown',
            'agent_name': side_data.get('agent_name') or 'Not entered',
            'represented': side_data.get('represented'),
            'amount_cents': (
                side_values.get('total_cents')
                if side_values.get('state') == 'draft' else None
            ),
            'amount_state': side_values.get('state'),
        })
    agent_payout_form = None
    if (
        not read_only and request.GET.get('agent_payout') == '1'
        and payout_summary.get('can_record_agent_payout')
    ):
        agent_payout_form = CommissionPayoutPaymentForm(
            payment_type='agent_payout',
            initial={
                'amount': from_cents(payout_summary['transfer_cap_cents']),
                'paid_to': file.assigned_agents_label,
            },
        )
    commission_payout_form = None
    commission_payout_side = ''
    commission_payout_payee = ''
    if not read_only:
        if payout_summary['can_record_outside']:
            amount_row = next(
                (row for row in payout_summary['outside_rows']
                 if row['state'] == 'amount' and row['amount_cents'] > 0),
                None,
            )
            commission_payout_side = amount_row['side'] if amount_row else ''
            if amount_row and amount_row['brokerage_name'] not in {'Unknown', 'Not entered'}:
                commission_payout_payee = amount_row['brokerage_name']
            commission_payout_form = CommissionPayoutPaymentForm(
                payment_type='outside_brokerage',
                initial={
                    'amount': from_cents(payout_summary['outside_cap_cents']),
                    'paid_to': commission_payout_payee,
                },
            )
        elif payout_summary['can_transfer']:
            commission_payout_form = CommissionPayoutPaymentForm(
                payment_type='brokerage_account',
                initial={
                    'amount': from_cents(payout_summary['transfer_cap_cents']),
                    **({'method': 'direct_transfer', 'paid_to': 'CB Elite brokerage chequing'}
                       if payout_summary['resale'] else {}),
                },
            )
        elif payout_summary['can_record_lawyer']:
            lawyer_initial = {
                'amount': from_cents(payout_summary['lawyer_suggested_cents']),
            }
            if payout_summary['resale']:
                lawyer = file.file_contacts.filter(role__in=['lawyer_seller', 'lawyer_dual']).first()
                if lawyer:
                    lawyer_initial['paid_to'] = lawyer.snapshot_company or lawyer.snapshot_display_name
            if payout_summary.get('is_new_home'):
                builder_lawyer = authorized_builder_lawyer_name(file)
                if builder_lawyer:
                    lawyer_initial['paid_to'] = builder_lawyer
            commission_payout_form = CommissionPayoutPaymentForm(
                payment_type='seller_lawyer', initial=lawyer_initial,
            )

    # Conditions, allocations, waiver/preview and completion state.
    file_conditions = list(file.conditions.select_related('created_by').all())
    can_edit_conditions = False
    if not is_void and not is_cancelled and not file.is_completed:
        if not read_only:
            can_edit_conditions = True
        elif (
            request.user.role == 'agent'
            and file.created_by_id == request.user.id
            and file.status == 'pending'
            and file.review_status in {'draft', 'corrections_requested'}
            and files_for_user(request.user).filter(pk=file.pk).exists()
        ):
            can_edit_conditions = True
    condition_form = FileConditionForm() if can_edit_conditions else None
    allocation_plan = None
    payout_preview = None
    completion_blockers = []
    closing_blockers = []
    posted_agent_payouts = []
    cap_payout_receipts = []
    split_waivers = []
    commission_reconciliation = None
    if not read_only and tab == 'billing' and cap_spec_mode():
        from agents.reconciliation import commission_reconciliation as _reconcile
        commission_reconciliation = _reconcile(file)
    if not read_only:
        from agents.models import CapPayoutReceipt
        allocation_plan = agent_allocations_plan(file)
        payout_preview = payout_push_preview(file, actor=request.user)
        completion_blockers = file_completion_blockers(file)
        payout_blockers = set(payout_preview.get('blockers') or [])
        closing_blockers = [
            blocker for blocker in completion_blockers
            if blocker not in payout_blockers
        ]
        posted_agent_payouts = list(
            file.agent_payouts.select_related('agent', 'created_by', 'adjusts').order_by(
                '-payout_date', '-pk',
            )
        )
        agent_payout_progress = agent_payout_progress_summary(
            file, sides=sides, preview=payout_preview,
        )
        payout_summary.update({
            'agent_paid_cents': agent_payout_progress['posted_cents'],
            'agent_payout_expected_cents': agent_payout_progress['expected_cents'],
            'remaining_agent_payable_cents': agent_payout_progress['remaining_cents'],
            'agent_fully_paid': agent_payout_progress['fully_paid'],
            'agent_partially_paid': agent_payout_progress['partially_paid'],
            'agent_payout_recorded': agent_payout_progress['fully_paid'],
            'agent_payment_status': {
                'paid': 'Paid',
                'partial': 'Partially paid',
            }.get(agent_payout_progress['status'], 'Pending / not recorded'),
        })
        cap_payout_receipts = list(
            CapPayoutReceipt.objects.filter(file=file).select_related(
                'payout', 'agent',
            ).order_by('pk')
        )
        split_waivers = list(
            file.split_waivers.filter(active=True).select_related('agent', 'created_by')
        )

    workspace_tasks = list(file.workspace_tasks.select_related(
        'assigned_user', 'assigned_role', 'document', 'completed_by', 'reviewed_by',
    ).all())
    task_action_forms = {
        task.pk: WorkspaceTaskActionForm(
            transaction_file=file, prefix=f'task-{task.pk}',
            initial={
                'assigned_user': task.assigned_user_id,
                'due_date': task.due_date,
                'document': task.document_id,
            },
        )
        for task in workspace_tasks
    }
    can_manage_tasks = has_permission(request.user, 'task.manage')
    can_upload_documents = has_permission(request.user, 'document.upload')
    can_manage_people = has_permission(request.user, 'people.manage')
    builder_lawyer_configured = False
    builder_lawyer_display = ''
    if not read_only:
        builder_lawyer_configured = bool(builder_lawyer_authorized_names(file))
        if builder_lawyer_configured:
            builder_lawyer_display = authorized_builder_lawyer_name(file)
    financial_shortfall = (
        {
            'posted_balance_cents': 0,
            'cleared_available_cents': 0,
            'pending_clearance_cents': 0,
            'ledger_shortfall_cents': 0,
            'cleared_shortfall_cents': 0,
            'shortfall_cents': 0,
            'on_hold': False,
            'hold_reason': '',
            'financial_hold_reason': False,
            'resolved_pending_review': False,
        }
        if read_only else financial_shortfall_state(file)
    )

    # Never expose trust data through an agent file view context.
    if read_only:
        trust_rows = []
        trust_current_cents = 0
        trust_profile = None
        buyer_transfer_recipients = {
            'listing_brokerage': [], 'seller_lawyer': [],
        }
        trust_cleared_available_cents = 0
        trust_paid_out_cents = 0
        trust_deposits_received_cents = 0
        trust_breakdown = {'opening': None, 'opening_cents': 0, 'additional_cents': 0,
                           'additional_count': 0, 'balance_payments_cents': 0,
                           'received_since_initial_cents': 0,
                           'received_since_initial_count': 0}
        agent_trust_history_rows = []
        trust_net_cents = 0
        buyer_summary = {
            'workflow_kind': '', 'listing_transfer_eligible': False,
            'deposit_transfer_available': False, 'deposit_transferred': False,
            'listing_transfer_ready': False,
            'deposit_held_cents': 0, 'cleared_cents': 0,
            'total_buyer_deposit_cents': 0, 'cleared_buyer_deposit_cents': 0,
            'pending_clearance_cents': 0,
            'listing_transfer_outstanding_cents': 0, 'listing_paid_cents': 0,
            'transferred_cents': 0, 'remaining_transferable_cents': 0,
            'listing_transfer_remaining_cents': 0,
            'listing_transfer_deadline': None,
            'listing_transfer_deadline_basis': '', 'listing_transfer_deadline_original': None,
            'listing_transfer_overdue_days': 0,
            'acceptance_date': None, 'authorized_listing_brokerage': '',
            'listing_brokerage_authorized_name': '',
            'authorized_seller_lawyer': '',
            'listing_brokerage_ready': False, 'seller_lawyer_ready': False,
            'listing_brokerage_recipients': [],
            'seller_lawyer_recipients': [],
            'buyer_transfer_recipients': {
                'listing_brokerage': [], 'seller_lawyer': [],
            },
            'listing_brokerage_missing_message': '',
            'seller_lawyer_missing_message': '',
            'listing_transfer_block_reason': '', 'listing_transfer_status': '',
            'refund_paid_cents': 0, 'refund_outstanding_cents': 0,
            'commission_expected_cents': 0, 'commission_received_cents': 0,
            'commission_outstanding_cents': 0,
            'other_non_trust_receipts_cents': 0,
            'commission_collection_date': None,
            'commission_collection_status': '',
            'commission_collection_complete': False,
            'has_eligible_commission_receipt': False,
            'agent_payment_status': '', 'has_non_trust_receipt': False,
        }
        guided_next_action = None
        non_trust_form = None
        non_trust_receipts = []
        trust_credit_cents = 0
        trust_debit_cents = 0
        deposits = []
        balance_payments = []
        payouts = []
        outside = None
        outside_form = None
        outside_editing = False
        imported_deposit = None
        trust_form = None
        trust_profile_form = None
        trust_deposit_form = None
        trust_balance_form = None
        trust_payout_form = None
        return_trust_form = None
        return_trust_editing = False
        commission_payout_form = None
        agent_payout_form = None
        payout_records = []
        paid_to_rows = []
        payout_summary = {
            'applies': False, 'cancelled': is_cancelled, 'complete': False,
            'expected_cents': 0, 'commission_cents': 0, 'gst_cents': 0,
            'current_cents': 0, 'status': 'incomplete', 'workflow': 'incomplete',
            'started': False, 'stale_reason': '', 'outside_rows': [],
            'can_start': False, 'can_record_outside': False,
            'can_transfer': False, 'can_record_agent_payout': False,
            'can_record_lawyer': False, 'agent_paid_cents': 0,
            'trust_agent_paid_cents': 0, 'agent_payout_expected_cents': 0,
            'remaining_agent_payable_cents': 0, 'agent_fully_paid': False,
            'agent_partially_paid': False, 'agent_payout_recorded': False,
            'agent_payment_status': 'Pending / not recorded',
        }
    else:
        pass

    file_edit_form = None
    file_edit_condition_formset = None
    file_edit_editing = False
    if (
        not read_only and not is_void and not is_cancelled and not file.is_completed
        and request.GET.get('file_edit') == '1'
    ):
        file_edit_form = TransactionFileForm(
            instance=file, allow_file_number_assignment=not file.file_number,
        )
        if request.GET.get('from') == 'billing':
            file_edit_form.fields['sale_price'].widget.attrs['data-dialog-autofocus'] = 'true'
        file_edit_condition_formset = FileConditionFormSet(
            queryset=file.conditions.all(), prefix='conditions',
        )
        file_edit_editing = True
    broker_payout_approval = None
    can_set_broker_review = False
    if not read_only:
        broker_payout_approval = payout_approval_state(file, preview=payout_preview)
        can_set_broker_review = is_broker(request.user)
    # Outstanding actual monthly dues shown beside today's deduction (P02).
    agent_monthly_dues = {}
    if not read_only and tab == 'billing':
        from agents.services import monthly_due_ledger
        from transactions.services import assigned_agents
        for agent in assigned_agents(file):
            ledger = monthly_due_ledger(agent)
            agent_monthly_dues[agent.pk] = {
                'outstanding_cents': ledger.get('outstanding_cents', 0),
                'outstanding': ledger.get('outstanding'),
                'focus_period': ledger.get('focus_period') or timezone.localdate().replace(day=1),
                'ledger': ledger,
            }
    clear_trust_account = None
    clear_trust_form = None
    if not read_only and file.status != 'sold' and (
        tab == 'billing' or is_buyer_new_home
    ):
        from billing.forms import ClearTrustAccountForm
        from billing.services import clear_trust_account_state
        clear_trust_account = clear_trust_account_state(file)
        if (tab == 'billing' and request.GET.get('clear_trust') == '1'
                and clear_trust_account.get('visible')
                and clear_trust_account.get('can_clear')):
            clear_trust_form = ClearTrustAccountForm(initial={
                'amount': clear_trust_account.get('amount'),
                'date_paid': timezone.localdate(),
                'method': 'direct_transfer',
            })
            eligible_transfer = clear_trust_account.get('eligible_transfer_cents') or 0
            if eligible_transfer > 0:
                clear_trust_form.fields['amount'].widget.attrs['max'] = (
                    f'{from_cents(eligible_transfer):.2f}'
                )
    payout_recorded = any(
        payout.kind == 'payout' for payout in posted_agent_payouts
    )
    payload_action = ''
    if (tab == 'billing' and can_set_broker_review
            and _payload_ready(file, payout_preview, broker_payout_approval)
            and _broker_payment_files(request.user).filter(pk=file.pk).exists()):
        queued = PayloadItem.objects.filter(file=file, fingerprint=broker_payout_approval['fingerprint'])
        payload_action = 'queued' if queued.exists() else 'push'
    payment_form = None
    if (not read_only and tab == 'billing' and not file.is_completed and not payout_recorded
            and broker_payout_approval['approved'] and payout_preview['can_push']
            and payload_action != 'queued'):
        payment_form = PayoutPushForm(initial={'payout_date': file.payout_date or timezone.localdate()})
    payer_names = []
    if not read_only and (deposit_form or balance_form):
        payer_names = office_payer_names(request.user)
        if payer_names:
            for receipt_form, field in ((deposit_form, 'payer'), (balance_form, 'received_from')):
                if receipt_form and field in receipt_form.fields:
                    receipt_form.fields[field].widget.attrs['list'] = 'saved-trust-payers'
    renewal_event = _renewal_event(file, request.user)
    listing_editable = may_manage_listing(file, request.user)
    refund_priority = not read_only and previous_offer_unsettled(file)
    listing_dialog = request.GET.get('listing') if listing_editable else None
    listing_form = offer_form = offer_conditions = None
    if listing_dialog == 'listing':
        listing_form = ListingForm(initial={
            'list_price': from_cents(file.list_price_cents) if file.list_price_cents else None,
            'list_date': file.list_date, 'listing_expiry': file.listing_expiry,
        })
    if listing_dialog == 'offer':
        offer_form = ListingOfferForm(initial={
            'sale_price': from_cents(file.sale_price_cents) if file.sale_price_cents else None,
            'offer_date': file.offer_date, 'acceptance_date': getattr(file.trust_profile, 'acceptance_date', None)
            if hasattr(file, 'trust_profile') else None,
            'possession_date': file.possession_date, 'multiple_offers': file.multiple_offers,
        })
        offer_conditions = _make_condition_formset(request, file)[0]
    uncleared_payments = []
    if not read_only and tab in ('billing', 'trust'):
        uncleared_payments = pending_bank_clearance(file)
    office_earnings_rows = []
    expected_payout_calc_cents = 0
    if not read_only and payout_preview:
        posted_by_agent = {}
        for payout in posted_agent_payouts:
            posted_by_agent[payout.agent_id] = (
                posted_by_agent.get(payout.agent_id, 0)
                + (payout.net_payout_cents or 0)
            )
        expected_payout_calc_cents = sum(
            (row.get('net_payout_cents') or 0)
            for row in payout_preview.get('rows') or []
        )
        for row in payout_preview.get('rows') or []:
            net_cents = row.get('net_payout_cents') or 0
            paid_cents = posted_by_agent.get(row['agent'].pk, 0)
            office_earnings_rows.append({
                'agent': row['agent'],
                'sides_label': row.get('sides_label') or '',
                'gross_before_gst_cents': row.get('gross_before_gst_cents') or 0,
                'gst_cents': row.get('gst_cents') or 0,
                'gross_including_gst_cents': row.get('gross_including_gst_cents') or 0,
                'office_split_cents': row.get('office_split_cents') or 0,
                'other_deductions_cents': row.get('other_deductions_cents') or 0,
                'net_payout_cents': net_cents,
                'paid_cents': paid_cents,
                'remaining_cents': max(0, net_cents - paid_cents),
            })
    if read_only:
        agent_payout_progress = {
            'expected_cents': 0, 'posted_cents': 0, 'remaining_cents': 0,
            'has_posted_payout': False, 'fully_paid': False,
            'partially_paid': False, 'status': 'unpaid',
        }
    agent_payment_update = _agent_payment_update(request.user, file) if read_only else None
    history_filter = (request.GET.get('history') or 'all').strip().lower()
    if history_filter not in {'all', 'active', 'reversed', 'nsf', 'voided'}:
        history_filter = 'all'
    if read_only:
        filtered_trust_history_rows = agent_trust_history_rows
    else:
        all_history_rows = trust_history_rows(file)
        if history_filter == 'all':
            filtered_trust_history_rows = all_history_rows
        elif history_filter == 'active':
            filtered_trust_history_rows = [
                row for row in all_history_rows if not row.get('is_void')
            ]
        elif history_filter == 'voided':
            filtered_trust_history_rows = [
                row for row in all_history_rows if row.get('is_void')
            ]
        elif history_filter == 'reversed':
            filtered_trust_history_rows = [
                row for row in all_history_rows
                if not row.get('is_void') and (
                    getattr(row['entry'], 'has_reversal', False)
                or getattr(row['entry'], 'reverses_payout_id', None)
                or getattr(row['entry'], 'reverses_balance_payment_id', None)
                or getattr(row['entry'], 'reverses_deposit_id', None)
                or getattr(row['entry'], 'is_credit_reversal', False)
                )
            ]
        else:  # nsf
            filtered_trust_history_rows = [
                row for row in all_history_rows
                if getattr(row['entry'], 'payment_type', '') == 'nsf_reversal'
                or (
                    getattr(row['entry'], 'reversal_kind', '') == 'nsf'
                )
                or (
                    getattr(row['entry'], 'has_reversal', False)
                    and not getattr(row['entry'], 'reverses_payout_id', None)
                    and getattr(getattr(row['entry'], 'reversal_payout', None),
                                'reversal_kind', '') != 'correction'
                )
            ]
    context = {
        'file': file,
        'read_only': read_only,
        'trust_deposit_late': _trust_form_is_late(deposit_form),
        'trust_balance_late': _trust_form_is_late(balance_form),
        'billing_terms_open': billing_terms_open,
        'collection_open': collection_open,
        'billing_is_draft': billing_is_draft,
        'is_void': is_void,
        'is_cancelled': is_cancelled,
        'is_buyer_resale': is_buyer_resale,
        'is_buyer_new_home': is_buyer_new_home,
        'is_simplified_buyer_trust': is_simplified_buyer_trust,
        'trust_receiving_brokerage_name': RECEIVING_BROKERAGE_NAME,
        'trust_visible': trust_visible,
        'billing_visible': billing_visible,
        'can_add_contacts': can_add_file_contacts(request.user, file),
        'deduction_form': deduction_form,
        'deduction_editing_agent_id': deduction_editing_agent_id,
        'is_admin_view': not read_only,
        'tab': tab,
        'billing_accessible': billing_open,
        'cap_posted': cap_posted(file),
        'cap_spec_mode': cap_spec_mode(),
        'details_form': None if read_only else FileDetailsForm(instance=file),
        'details_editing': (
            request.GET.get('edit') == '1' and not read_only
            and not is_void and not is_cancelled and not file.is_completed
        ),
        'trust_form': None if read_only else TrustBalanceRecordForm(instance=file),
        'trust_editing': request.GET.get('trust_edit') == '1' and not read_only,
        'trust_rows': trust_rows,
        'trust_current_cents': trust_current_cents,
        'trust_profile': trust_profile,
        'trust_profile_form': None if read_only else TrustFileProfileForm(instance=trust_profile),
        'trust_cleared_available_cents': trust_cleared_available_cents,
        'trust_awaiting_clearance_cents': (
            0 if read_only
            else financial_shortfall['pending_clearance_cents']
        ),
        'financial_shortfall': financial_shortfall,
        'trust_paid_out_cents': trust_paid_out_cents,
        'trust_deposits_received_cents': trust_deposits_received_cents,
        'trust_breakdown': trust_breakdown if read_only else trust_opening_breakdown(file),
        'trust_history_rows': filtered_trust_history_rows,
        'trust_history_filter': history_filter,
        'trust_net_cents': trust_net_cents if read_only else (
            0 if (
                file.representation == 'buyer'
                and (file.deal_type or 'resale') == 'resale'
            )
            else (billing_totals['total_cents'] - trust_current_cents)
        ),
        'holiday_warnings': (
            [] if read_only
            else holiday_configuration_warnings() + reconciliation_configuration_warnings()
        ),
        'listing_brokerage_transfer_eligible': (
            listing_brokerage_transfer_applies(file) if not read_only else False
        ),
        'trust_pending_clearance_cents': 0 if read_only else payout_summary['pending_clearance_cents'],
        'buyer_trust_summary': buyer_summary,
        'guided_next_action': (
            None if read_only else _guided_trust_next_action(
                file, trust_profile, trust_rows, trust_current_cents,
                trust_cleared_available_cents, payout_summary, buyer_summary,
                financial_shortfall=financial_shortfall,
                payout_preview=payout_preview,
                broker_payout_approval=broker_payout_approval,
                completion_blockers=completion_blockers,
                posted_agent_payouts=posted_agent_payouts,
                clear_trust_account=clear_trust_account,
            )
        ),
        'non_trust_receipts': (
            [] if read_only else list(file.non_trust_receipts.all())
        ),
        'commission_snapshots': (
            [] if read_only else list(file.commission_snapshots.all())
        ),
        'non_trust_form': non_trust_form,
        'can_manage_receipts': can_manage_receipts,
        'non_trust_editing': not read_only and request.GET.get('commission') == '1',
        'trust_credit_cents': sum(row['credit_cents'] or 0 for row in trust_rows),
        'trust_debit_cents': sum(row['debit_cents'] or 0 for row in trust_rows),
        'legacy_record_locked': (
            imported_deposit is not None and imported_deposit.is_posted
        ),
        'trust_deposits': deposits,
        'trust_balance_payments': balance_payments,
        'trust_deposit_form': deposit_form,
        'trust_deposit_editing': deposit_editing,
        'trust_balance_form': balance_form,
        'trust_balance_editing': balance_editing,
        'trust_acceptance_editing': (
            not read_only and tab == 'trust'
            and request.GET.get('acceptance') == '1' and not is_void
        ),
        'trust_payout_form': payout_form,
        'trust_payout_editing': payout_editing,
        'trust_payout_transfer_mode': payout_transfer_mode,
        'trust_payout_transfer_purpose': payout_transfer_purpose,
        'trust_payout_form_purpose': payout_form_purpose,
        'buyer_transfer_recipients': buyer_transfer_recipients,
        'return_trust_form': return_trust_form,
        'return_trust_editing': return_trust_editing,
        'trust_payouts': payouts,
        'refund_sources': [] if read_only else _all_refund_sources(file),
        'void_form': void_form,
        'void_editing': void_editing,
        'cancel_form': cancel_form,
        'cancel_editing': cancel_editing,
        'outside_brokerage': outside,
        'outside_form': outside_form,
        'outside_agreements': (
            [] if read_only else list(
                file.outside_brokerage_agreements.select_related('created_by').all()
            )
        ),
        'outside_agreement_form': (
            None if read_only else OutsideBrokerageAgreementForm()
        ),
        'outside_editing': outside_editing,
        'payout_records': payout_records,
        'paid_to_rows': paid_to_rows,
        'commission_payout': payout_summary,
        'commission_payout_form': commission_payout_form,
        'commission_payout_side': commission_payout_side,
        'commission_payout_payee': commission_payout_payee,
        'builder_lawyer_configured': (
            False if read_only else builder_lawyer_configured
        ),
        'builder_lawyer_display': '' if read_only else builder_lawyer_display,
        'agent_payout_form': agent_payout_form,
        'workspace_tasks': workspace_tasks,
        'workspace_progress': workspace_task_progress(file),
        'workspace_documents': list(
            file.workspace_documents.select_related('uploaded_by').all()
        ),
        'workspace_participants': workspace_participants(file),
        'workspace_events': list(
            file.workspace_events.select_related('actor').all()[:50]
        ),
        'workspace_template_form': ApplyTemplateForm(transaction_file=file),
        'task_create_form': WorkspaceTaskCreateForm(),
        'task_action_forms': task_action_forms,
        'workspace_document_form': WorkspaceDocumentForm(),
        'workspace_participant_form': WorkspaceParticipantForm(transaction_file=file),
        'can_manage_tasks': can_manage_tasks,
        'can_upload_documents': can_upload_documents,
        'can_manage_people': can_manage_people,
        'has_legacy_trust_record': False if read_only else any([
            file.trust_balance_cents is not None,
            file.date_cheque_received,
            file.date_cheque_deposited,
            file.balance_cents is not None,
            file.balance_received_date,
            file.balance_deposited_date,
        ]),
        'has_calendar_dates': bool(file_calendar_date_events(file)),
        'file_contacts': links,
        'review_comments': review_comments,
        'payout_issue': pending_payout_issue(file) if not read_only else None,
        'can_flag_payout_issue': (
            not read_only and resale_settlement(file) and file.status == 'active'
            and file.review_status == 'approved' and not file.is_completed and not file.agent_payouts.exists()
        ),
        'submission_actions': submission_actions,
        'billing_sides': sides,
        'commission_reconciliation': commission_reconciliation,
        'billing_totals': billing_totals,
        'billing_incomplete_reason': side_completion_reason(),
        'billing_gaps': billing_gaps,
        'office_breakdown': office_breakdown_summary(file),
        'office_breakdowns': [
            row for row in office_breakdowns(file)
            if not read_only or getattr(row['agent'], 'user_id', None) == request.user.id
        ],
        'file_conditions': file_conditions,
        'condition_form': condition_form,
        'can_edit_conditions': can_edit_conditions,
        'price_comparison': price_comparison(
            file.list_price_cents, file.sale_price_cents,
        ),
        'internal_comments': internal_comments,
        'legacy_internal_note': legacy_internal_note,
        'can_assign_file_number': (
            not read_only and not file.file_number and not is_void
        ),
        'renewal_event': renewal_event,
        'renewal_form': ListingRenewalForm() if renewal_event else None,
        'can_reactivate_file': (
            not read_only and not renewal_event and file.status in {'void', 'cancelled'}
            and user_can_reactivate_file(request.user)
        ),
        'can_view_file_history': not read_only,
        'file_history_editing': (
            not read_only and request.GET.get('file_history') == '1'
        ),
        'file_history_events': [] if read_only else file_history_events(file),
        'allocation_plan': allocation_plan,
        'allocation_agents_by_side': {
            side: side_agent_lists(file).get(side, [])
            for side in ('buyer', 'seller')
        } if not read_only else {'buyer': [], 'seller': []},
        'payout_preview': payout_preview,
        'payment_form': payment_form,
        'uncleared_payments': uncleared_payments,
        'payer_names': payer_names,
        'pending_cheques': TrustPayout.pending_cheques().filter(file=file) if not read_only else [],
        'refund_priority': refund_priority,
        'listing_editable': listing_editable,
        'listing_dialog': listing_dialog,
        'listing_form': listing_form,
        'offer_form': offer_form,
        'offer_conditions': offer_conditions,
        'trade_label': file.trade_reference or file.trade_label(file.offer_number),
        'posted_agent_payouts': posted_agent_payouts,
        'agent_payout_progress': agent_payout_progress,
        'cap_payout_receipts': cap_payout_receipts,
        'payout_correction_form': PayoutCorrectionForm() if not read_only else None,
        'completion_blockers': completion_blockers,
        'closing_blockers': closing_blockers,
        'split_waivers': split_waivers,
        'can_reply_review': read_only and not is_void and not is_cancelled,
        'agent_can_void_file': (
            read_only and not is_void
            and file.created_by_id == request.user.id
            and file.review_status == 'draft'
            and file.status == 'pending'
            and not file.is_completed
        ),
        'agent_owned_voided_file': (
            read_only and is_void and file.created_by_id == request.user.id
        ),
        'file_edit_form': file_edit_form,
        'file_edit_condition_formset': file_edit_condition_formset,
        'file_edit_editing': file_edit_editing,
        'broker_payout_approval': broker_payout_approval,
        'can_set_broker_review': can_set_broker_review,
        'can_print_trust_cheque': (
            tab == 'trust' and can_set_broker_review and not file.is_completed
            and _broker_payment_files(request.user).filter(pk=file.pk, review_status='approved').exists()
        ),
        'payload_action': payload_action,
        'agent_monthly_dues': agent_monthly_dues,
        'clear_trust_account': clear_trust_account,
        'clear_trust_form': clear_trust_form,
        'office_earnings_rows': office_earnings_rows,
        'expected_payout_calc_cents': expected_payout_calc_cents,
        'payout_recorded': payout_recorded if not read_only else False,
        'agent_payment_update': agent_payment_update,
        'file_acceptance_date': (
            getattr(getattr(file, 'trust_profile', None), 'acceptance_date', None)
        ),
        'status_transition_choices': [
            choice for choice in editable_file_status_choices()
            if choice[0] != file.status
        ] if not read_only else [],
        'can_use_status_menu': bool(
            not read_only and file.review_status == 'approved'
            and file.status in {'pending', 'active', 'sold'}
            and not file.is_completed
        ),
        'can_void_or_cancel': bool(
            not read_only and file.review_status == 'approved'
            and file.status in {'pending', 'active', 'sold'}
            and not file.is_completed
        ),
        'has_unresolved_conditions': any(not c.actual_removal_date or c.removed_late for c in file_conditions),
        'missing_review_dates': (
            _missing_review_dates(file) if read_only and file.created_by_id == request.user.pk
            and file.review_status in ('draft', 'corrections_requested') else []
        ),
        'draft_deletable': file.offer_number == 1 and not (
            file.trust_deposits.exists() or file.trust_balance_payments.exists()
            or file.trust_payouts.exists() or void_file_blocker(file)
        ) if read_only and file.review_status == 'draft' else False,
        'header_parties': header_parties,
        'can_finalize_now': bool(
            not read_only and file.review_status == 'approved'
            and file.status == 'pending' and not file.is_completed and not refund_priority
            and not unresolved_file_conditions(file).exists()
        ),
        'ready_to_close': bool(
            not read_only and file.status in {'active', 'sold'}
            and not file.is_completed and not completion_blockers
        ),
    }
    context['contact_modal_mode'] = None
    if tab == 'contacts' and not is_void:
        from contacts.views import (
            build_contact_add_modal_context, build_contact_edit_modal_context,
        )
        if context['can_add_contacts'] and request.GET.get('contact_add') == '1':
            modal = build_contact_add_modal_context(
                request, file.pk, role_value=request.GET.get('role', ''),
            )
            if modal:
                context.update(modal)
        elif request.GET.get('contact_edit') and not read_only:
            raw_link = (request.GET.get('contact_edit') or '').strip()
            if raw_link.isdigit():
                modal = build_contact_edit_modal_context(request, file.pk, int(raw_link))
                if modal:
                    context.update(modal)
    if read_only:
        # Never serialize office-only conversation data into an agent view.
        context.pop('internal_comments', None)
        context.pop('legacy_internal_note', None)
    return context


def file_detail(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by', 'reviewed_by',
        ),
        pk=pk,
    )
    return render(request, 'transactions/file_detail.html', _detail_context(request, file, False))


def agent_file_detail(request, pk):
    """Object-level permission: any file where this agent represents a side,
    plus their own assigned, unsubmitted voided drafts."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    visible_ids = files_for_user(request.user).values_list('pk', flat=True)
    file = get_object_or_404(
        TransactionFile.objects.filter(
            Q(pk__in=visible_ids)
            | Q(pk__in=_agent_voided_drafts(request.user))
        ).select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user',
            'created_by', 'reviewed_by',
        ),
        pk=pk,
    )
    return render(request, 'transactions/file_detail.html', _detail_context(request, file, True))


def agent_file_calendar_dates(request, pk):
    """Explicit agent confirmation page for file date calendar actions."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    file = get_object_or_404(files_for_user(request.user), pk=pk)
    if file.status == 'void':
        messages.error(request, 'Calendar actions are not available for voided files.')
        return redirect('agent_file_detail', pk=file.pk)
    events = file_calendar_date_events(file)
    by_key = {event['source_key']: event for event in events}
    write_available, write_reason = google_write_available(request.user)
    if request.method == 'POST' and request.POST.get('confirmed') == '1':
        selected_keys = request.POST.getlist('event_key')
        selected = [by_key[key] for key in selected_keys if key in by_key]
        if not selected:
            messages.error(request, 'Choose at least one current file date to prepare.')
        else:
            mode = request.POST.get('action') or 'ics'
            try:
                result = prepare_calendar_actions(
                    request.user, selected, mode=mode, actor=request.user,
                )
            except CalendarActionError as exc:
                messages.error(request, str(exc))
            else:
                if mode == 'ics':
                    response = HttpResponse(
                        build_ics(result['all']),
                        content_type='text/calendar; charset=utf-8',
                    )
                    response['Content-Disposition'] = (
                        f'attachment; filename="file-{file.file_number}-dates.ics"'
                    )
                    response['X-Content-Type-Options'] = 'nosniff'
                    response['Cache-Control'] = 'private, no-store'
                    return response
                messages.success(
                    request,
                    f'{len(result["created"])} calendar date(s) added to your Google Calendar. '
                    'No automatic changes will be made if the file dates change later.',
                )
                return redirect('agent_file_detail', pk=file.pk)
    selected_keys = set(request.POST.getlist('event_key')) or set(by_key)
    return render(request, 'transactions/agent_file_calendar.html', {
        'file': file,
        'events': events,
        'selected_keys': selected_keys,
        'write_available': write_available,
        'write_reason': write_reason,
    })


# -- transaction workspace -------------------------------------------------
def _workspace_file(request, pk, codename=None):
    if not request.user.is_authenticated:
        return None, redirect('admin_login')
    transaction_file = get_object_or_404(TransactionFile, pk=pk)
    if not can_access_workspace(request.user, transaction_file, codename):
        raise PermissionDenied('You do not have access to this workspace action.')
    return transaction_file, None


def _file_redirect(transaction_file, tab):
    return redirect(f'{transaction_file.get_absolute_url()}?tab={tab}')


@require_POST
def workspace_apply_template(request, pk):
    transaction_file, denied = _workspace_file(request, pk, 'task.manage')
    if denied:
        return denied
    form = ApplyTemplateForm(request.POST, transaction_file=transaction_file)
    if form.is_valid():
        template = form.cleaned_data['template']
        created = apply_task_template(transaction_file, template, request.user)
        AuditLog.record(
            request.user, 'Task template applied', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number}: “{template.name}” ({len(created)} tasks)',
        )
        messages.success(
            request, f'Applied “{template.name}”: {len(created)} task(s) created.',
        )
    else:
        messages.error(request, 'Choose a task template available to this office.')
    return _file_redirect(transaction_file, 'tasks')


@require_POST
def workspace_task_add(request, pk):
    transaction_file, denied = _workspace_file(request, pk, 'task.manage')
    if denied:
        return denied
    form = WorkspaceTaskCreateForm(request.POST)
    if form.is_valid():
        task = WorkspaceTask.objects.create(
            file=transaction_file,
            name=form.cleaned_data['name'],
            description=form.cleaned_data['description'],
            is_required=form.cleaned_data['is_required'],
            requires_review=form.cleaned_data['requires_review'],
            due_date=form.cleaned_data['due_date'],
            assigned_role=form.cleaned_data['assigned_role'],
        )
        record_workspace_event(transaction_file, request.user, 'Task added', task.name)
        AuditLog.record(
            request.user, 'Workspace task added', 'WorkspaceTask', task.pk,
            f'{transaction_file.file_number}: {task.name}',
        )
        messages.success(request, f'Task “{task.name}” added.')
    else:
        messages.error(request, 'The task could not be added. Check the entered values.')
    return _file_redirect(transaction_file, 'tasks')


@require_POST
def workspace_task_update(request, pk, task_pk):
    transaction_file, denied = _workspace_file(request, pk, 'task.manage')
    if denied:
        return denied
    task = get_object_or_404(WorkspaceTask, pk=task_pk, file=transaction_file)
    form = WorkspaceTaskActionForm(
        request.POST, transaction_file=transaction_file, prefix=f'task-{task.pk}',
    )
    if not form.is_valid():
        messages.error(request, 'The task update could not be saved. Check the entered values.')
        return _file_redirect(transaction_file, 'tasks')

    action = form.cleaned_data['action']
    task.assigned_user = form.cleaned_data.get('assigned_user')
    task.due_date = form.cleaned_data.get('due_date')
    task.document = form.cleaned_data.get('document')
    if action == 'complete':
        if task.requires_review and task.status != 'in_review':
            task.status = 'in_review'
            task.completed_at = None
            task.completed_by = None
            detail = 'sent for review'
        else:
            task.status = 'completed'
            task.completed_at = timezone.now()
            task.completed_by = request.user
            detail = 'completed'
    elif action == 'approve':
        if task.status != 'in_review':
            messages.error(request, 'Only a task in review can be approved.')
            return _file_redirect(transaction_file, 'tasks')
        task.status = 'completed'
        task.reviewed_at = timezone.now()
        task.reviewed_by = request.user
        task.completed_at = timezone.now()
        task.completed_by = request.user
        detail = 'review approved'
    elif action == 'reopen':
        task.status = 'pending'
        task.completed_at = None
        task.completed_by = None
        task.reviewed_at = None
        task.reviewed_by = None
        detail = 'reopened'
    else:
        detail = 'assignment saved'
    task.save()
    record_workspace_event(
        transaction_file, request.user, 'Task updated', f'{task.name}: {detail}',
    )
    AuditLog.record(
        request.user, 'Workspace task updated', 'WorkspaceTask', task.pk,
        f'{transaction_file.file_number}: {task.name} {detail}',
    )
    messages.success(request, f'Task “{task.name}” {detail}.')
    return _file_redirect(transaction_file, 'tasks')


@require_POST
def workspace_document_upload(request, pk):
    transaction_file, denied = _workspace_file(request, pk, 'document.upload')
    if denied:
        return denied
    form = WorkspaceDocumentForm(request.POST, request.FILES)
    if form.is_valid():
        document = form.save(commit=False)
        document.file = transaction_file
        document.uploaded_by = request.user
        document.save()
        record_workspace_event(
            transaction_file, request.user, 'Document uploaded', document.name,
        )
        AuditLog.record(
            request.user, 'Workspace document uploaded', 'WorkspaceDocument', document.pk,
            f'{transaction_file.file_number}: {document.name}',
        )
        messages.success(request, f'Document “{document.name}” uploaded privately.')
    else:
        messages.error(request, 'The document could not be uploaded. Check the file and fields.')
    return _file_redirect(transaction_file, 'documents')


@require_GET
def workspace_document_download(request, pk, document_pk):
    transaction_file, denied = _workspace_file(request, pk, 'document.view')
    if denied:
        return denied
    document = get_object_or_404(WorkspaceDocument, pk=document_pk, file=transaction_file)
    try:
        handle = document.uploaded_file.open('rb')
    except (FileNotFoundError, ValueError):
        raise Http404('The document file is missing from private storage.')
    filename = document.uploaded_file.name.rsplit('/', 1)[-1]
    response = FileResponse(handle, as_attachment=True, filename=filename)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
def workspace_participant_add(request, pk):
    transaction_file, denied = _workspace_file(request, pk, 'people.manage')
    if denied:
        return denied
    form = WorkspaceParticipantForm(request.POST, transaction_file=transaction_file)
    if form.is_valid():
        user = form.cleaned_data.get('user')
        contact = form.cleaned_data.get('contact')
        if user is not None:
            name = user.get_full_name() or user.email
            email = user.email
            is_external = False
        elif contact is not None:
            name = contact.display_name
            email = contact.email
            is_external = False
        else:
            name = form.cleaned_data['name']
            email = form.cleaned_data.get('email') or ''
            is_external = True
        participant = WorkspaceParticipant.objects.create(
            file=transaction_file, user=user, contact=contact, name=name,
            email=email, role=form.cleaned_data['role'], is_external=is_external,
        )
        record_workspace_event(
            transaction_file, request.user, 'Participant added',
            f'{participant.role}: {participant.name}',
        )
        AuditLog.record(
            request.user, 'Workspace participant added', 'WorkspaceParticipant',
            participant.pk,
            f'{transaction_file.file_number}: {participant.role} {participant.name}',
        )
        messages.success(request, f'{participant.role} “{participant.name}” added.')
    else:
        messages.error(request, 'The participant could not be added. Check the entered values.')
    return _file_redirect(transaction_file, 'people')


# -- task list templates (administrator) ------------------------------------
def _admin_redirect(request):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    return None


def task_template_list(request):
    denied = _admin_redirect(request)
    if denied:
        return denied
    return render(request, 'task_templates/list.html', {
        'templates': TaskTemplate.objects.prefetch_related('items', 'regions', 'offices'),
    })


def task_template_edit(request, pk=None):
    denied = _admin_redirect(request)
    if denied:
        return denied
    template = get_object_or_404(TaskTemplate, pk=pk) if pk else None
    form = TaskTemplateForm(request.POST or None, instance=template)
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        AuditLog.record(
            request.user, 'Task template saved', 'TaskTemplate', saved.pk, saved.name,
        )
        messages.success(request, 'Task template saved.')
        return redirect('task_template_edit', pk=saved.pk)
    item_form = TaskTemplateItemForm()
    return render(request, 'task_templates/form.html', {
        'template': template, 'form': form, 'item_form': item_form,
        'items': template.items.select_related('assigned_role').all() if template else [],
    })


@require_POST
def task_template_item_save(request, pk):
    denied = _admin_redirect(request)
    if denied:
        return denied
    template = get_object_or_404(TaskTemplate, pk=pk)
    item_id = request.POST.get('item') or ''
    instance = None
    if item_id.isdigit():
        instance = get_object_or_404(TaskTemplateItem, pk=int(item_id), template=template)
    form = TaskTemplateItemForm(request.POST, instance=instance)
    if form.is_valid():
        item = form.save(commit=False)
        item.template = template
        if instance is None:
            last = template.items.order_by('-position').first()
            item.position = (last.position + 1) if last else 0
        item.save()
        messages.success(request, 'Template task saved.')
    else:
        messages.error(request, 'The template task could not be saved. Check the entered values.')
    return redirect('task_template_edit', pk=template.pk)


@require_POST
def task_template_item_delete(request, pk, item_pk):
    denied = _admin_redirect(request)
    if denied:
        return denied
    template = get_object_or_404(TaskTemplate, pk=pk)
    item = get_object_or_404(TaskTemplateItem, pk=item_pk, template=template)
    item.delete()
    messages.success(request, 'Template task removed.')
    return redirect('task_template_edit', pk=template.pk)


@require_POST
def task_template_item_move(request, pk, item_pk, direction):
    denied = _admin_redirect(request)
    if denied:
        return denied
    template = get_object_or_404(TaskTemplate, pk=pk)
    item = get_object_or_404(TaskTemplateItem, pk=item_pk, template=template)
    items = list(template.items.order_by('position', 'pk'))
    index = items.index(item)
    target = index - 1 if direction == 'up' else index + 1
    if 0 <= target < len(items):
        other = items[target]
        item.position, other.position = other.position, item.position
        item.save(update_fields=['position'])
        other.save(update_fields=['position'])
    return redirect('task_template_edit', pk=template.pk)
