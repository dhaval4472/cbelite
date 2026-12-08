from urllib.parse import urlencode

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from billing.forms import MonthlyDueDeductionForm
from billing.models import FileMonthlyDueDeduction
from billing.services import (
    apply_file_cap_charge, billing_accessible, billing_sides_summary,
    billing_totals_summary, cap_posted, ensure_billing_sides,
    office_breakdown_summary, office_breakdowns, refresh_file_commission,
    side_completion_reason,
)
from contacts.services import sync_agent_contacts
from core.mixins import AdminRequiredMixin, AgentRequiredMixin
from core.models import AuditLog
from core.money import from_cents
from transactions.forms import FileDetailsForm, TransactionFileForm, TrustBalanceRecordForm
from transactions.models import TransactionFile
from transactions.services import allocate_file_number, files_for_user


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


def _filtered_files(request, queryset, allow_dates=False):
    """Apply the shared search/status filters plus the admin-only date range."""
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')
    if q:
        queryset = queryset.filter(Q(file_number__icontains=q) | Q(address__icontains=q))
    if status in dict(TransactionFile.STATUS_CHOICES):
        queryset = queryset.filter(status=status)

    dates = _file_date_filters(request, allow_dates)
    if dates['date_from']:
        queryset = queryset.filter(**{f"{dates['date_field']}__gte": dates['date_from']})
    if dates['date_to']:
        queryset = queryset.filter(**{f"{dates['date_field']}__lte": dates['date_to']})

    clear_params = {
        key: value for key, value in (('q', q), ('status', status)) if value
    }
    return queryset, {
        'q': q,
        'status': status,
        **dates,
        'date_clear_query': urlencode(clear_params),
    }


class FileListView(AdminRequiredMixin, ListView):
    model = TransactionFile
    template_name = 'transactions/list.html'
    context_object_name = 'files'
    paginate_by = 12

    def get_queryset(self):
        qs = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        )
        qs, self.filters = _filtered_files(self.request, qs, allow_dates=True)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.filters)
        context['status_choices'] = TransactionFile.STATUS_CHOICES
        context['date_fields'] = FILE_DATE_FIELDS
        context['is_admin_view'] = True
        context['add_url'] = reverse('file_add')
        context['add_label'] = 'Add File'
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'transactions/partials/file_results.html', context)
        return super().render_to_response(context, **response_kwargs)


class AgentFileListView(AgentRequiredMixin, ListView):
    model = TransactionFile
    template_name = 'transactions/agent_list.html'
    context_object_name = 'files'
    paginate_by = 12

    def get_queryset(self):
        qs = files_for_user(self.request.user).select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        )
        qs, self.filters = _filtered_files(self.request, qs)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.filters)
        context['status_choices'] = TransactionFile.STATUS_CHOICES
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'transactions/partials/file_results.html', context)
        return super().render_to_response(context, **response_kwargs)


def file_create(request):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    form = TransactionFileForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                file = form.save(commit=False)
                # Blank means the admin let the database sequence choose.
                file.file_number = (
                    form.cleaned_data.get('file_number') or allocate_file_number()
                )
                file.save()
                ensure_billing_sides(file)
                sync_agent_contacts(file, actor=request.user)
                AuditLog.record(request.user, 'File created', 'TransactionFile', file.pk,
                                f'{file.file_number} — {file.address}')
        except IntegrityError:
            # A concurrent create could take the same number between the form
            # check and the insert. Re-render with a readable field error.
            form.add_error('file_number', 'That file number was just used. Choose another.')
        else:
            messages.success(request, f'File {file.file_number} has been created.')
            return redirect('file_detail', pk=file.pk)
    return render(request, 'transactions/file_form.html', {
        'form': form, 'title': 'Add File', 'submit_label': 'Save File',
    })


def file_edit(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    form = TransactionFileForm(request.POST or None, instance=file)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            file = form.save()
            changed_sides = ensure_billing_sides(file)
            sync_agent_contacts(file, actor=request.user)
            if changed_sides and billing_accessible(file):
                refresh_file_commission(file, actor=request.user)
            AuditLog.record(request.user, 'File updated', 'TransactionFile', file.pk,
                            f'{file.file_number} file information updated')
            if changed_sides:
                AuditLog.record(request.user, 'Billing side assignment updated', 'TransactionFile', file.pk,
                                f'{file.file_number} — refreshed {", ".join(changed_sides)} side assignment')
        messages.success(request, 'File information has been saved.')
        return redirect('file_detail', pk=file.pk)
    return render(request, 'transactions/file_form.html', {
        'form': form, 'file': file, 'title': 'Edit File', 'submit_label': 'Save Changes',
    })


@require_POST
def file_finalize(request, pk):
    """Admin-only: open billing once all business policies are configured."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    detail_url = f'{file.get_absolute_url()}?tab=details'
    if file.status == 'active':
        messages.info(request, 'This file is already finalized; billing is open.')
        return redirect(detail_url)
    if file.status != 'pending':
        messages.error(request, 'Only Pending files can be finalized for billing.')
        return redirect(detail_url)

    with transaction.atomic():
        file.status = 'active'
        file.save(update_fields=['status', 'updated_at'])
        AuditLog.record(
            request.user, 'File finalized for billing', 'TransactionFile', file.pk,
            f'{file.file_number} finalized; billing is now open',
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
def file_details_update(request, pk):
    """Admin-only POST for the Details tab fields."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    form = FileDetailsForm(request.POST or None, instance=file)
    if request.method == 'POST' and form.is_valid():
        form.save()
        AuditLog.record(request.user, 'File details updated', 'TransactionFile', file.pk,
                        f'{file.file_number} details updated')
        messages.success(request, 'File details have been saved.')
    else:
        messages.error(request, 'Please correct the errors below.')
    return redirect(f"{file.get_absolute_url()}?tab=details&edit=1")


@require_POST
def trust_record_update(request, pk):
    """Admin-only POST for the editable Trust deposit record."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    form = TrustBalanceRecordForm(request.POST, instance=file)
    if form.is_valid():
        form.save()
        AuditLog.record(request.user, 'Trust deposit record updated', 'TransactionFile', file.pk,
                        f'{file.file_number} trust deposit record updated')
        messages.success(request, 'Trust deposit record has been saved.')
        return redirect(f"{file.get_absolute_url()}?tab=details")

    messages.error(request, 'Please correct the errors below.')
    context = _detail_context(request, file, False)
    context['trust_form'] = form
    context['trust_editing'] = True
    return render(request, 'transactions/file_detail.html', context)


def _detail_context(request, file, read_only):
    sides = billing_sides_summary(file)
    billing_open = billing_accessible(file)
    tab = request.GET.get('tab', 'details')
    if tab == 'billing' and not billing_open:
        tab = 'details'
        messages.info(request, 'Billing opens after this file is finalized.')
    links = list(file.file_contacts.select_related('contact').all())
    numbered = {}
    counters = {}
    for link in sorted(links, key=lambda item: item.pk):
        if link.role in {'buyer', 'seller'}:
            counters[link.role] = counters.get(link.role, 0) + 1
            numbered[link.pk] = f'{link.get_role_display()} — {counters[link.role]}'
        else:
            numbered[link.pk] = link.get_role_display()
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

    return {
        'file': file,
        'read_only': read_only,
        'deduction_form': deduction_form,
        'deduction_editing_agent_id': deduction_editing_agent_id,
        'is_admin_view': not read_only,
        'tab': tab,
        'billing_accessible': billing_open,
        'cap_posted': cap_posted(file),
        'details_form': None if read_only else FileDetailsForm(instance=file),
        'details_editing': request.GET.get('edit') == '1' and not read_only,
        'trust_form': None if read_only else TrustBalanceRecordForm(instance=file),
        'trust_editing': request.GET.get('trust_edit') == '1' and not read_only,
        'file_contacts': links,
        'billing_sides': sides,
        'billing_totals': billing_totals_summary(file, sides),
        'billing_incomplete_reason': side_completion_reason(),
        'office_breakdown': office_breakdown_summary(file),
        'office_breakdowns': office_breakdowns(file),
    }


def file_detail(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        ),
        pk=pk,
    )
    return render(request, 'transactions/file_detail.html', _detail_context(request, file, False))


def agent_file_detail(request, pk):
    """Object-level permission: any file where this agent represents a side."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    file = get_object_or_404(
        files_for_user(request.user).select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        ),
        pk=pk,
    )
    return render(request, 'transactions/file_detail.html', _detail_context(request, file, True))
