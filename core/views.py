from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import logout
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache
from pathlib import Path as FilePath
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.generic import TemplateView, View

from agents.models import AgentProfile
from agents.reminders import month_event_counts, month_events
from contacts.models import Contact
from core.addresses import (
    POSTAL_CODE, address_options, exact_winnipeg_match, mailing_fields, manitoba_addresses,
    winnipeg_gap, winnipeg_street_match,
)
from core.mixins import AdminRequiredMixin
from core.models import AuditLog, BusinessConfig, ConfirmedPostalCode
from core.money import from_cents
from transactions.models import TransactionFile
from transactions.services import pending_agent_review_queryset
from transactions.trust_exports import (
    build_csv_bytes, build_pdf_bytes, build_xlsx_bytes, csv_response,
    pdf_response, xlsx_response,
)
from transactions.services import (
    agent_volume_report, parse_as_of, shift_month, trust_account_report,
    trust_entry_payer_display, trust_ledger_trial_balance,
)
from transactions.volume_pdf import build_volume_report_pdf
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, adjustments_journal, correct_deadline,
    disbursements_journal, entry_deadline_info, fiscal_year_bounds,
    holiday_configuration_warnings, journal_reconciliation, late_deposits,
    LEDGER_FINGERPRINT_VERSION, ledger_fingerprint, lock_period,
    outstanding_items, receipts_journal, reconciliation_configuration_warnings,
    record_migration_review, save_reconciliation_record, stale_balances,
    unlock_period, year_end_package,
)
from transactions.models import (
    BusinessHoliday, BusinessHolidayCalendarReview, QuickBooksReconciliation,
    QuickBooksReconciliationHistory, TrustBalancePayment, TrustDeposit,
    TrustFileProfile, TrustMigrationReview, TrustPeriodLock,
)


def home(request):
    if not request.user.is_authenticated:
        return redirect('admin_login')
    return redirect('overview' if request.user.role == 'admin' else 'agent_home')


@require_POST
def logout_view(request):
    login_page = 'agent_login' if request.user.is_authenticated and request.user.role == 'agent' else 'admin_login'
    logout(request)
    messages.success(request, 'You have been signed out.')
    return redirect(login_page)


def health(request):
    return JsonResponse({'status': 'ok'})


def _is_admin(request):
    return request.user.is_authenticated and request.user.role == 'admin'


def file_suggestions(request):
    """Admin-only live suggestions for the Overview 'Find a file' box."""
    if not _is_admin(request):
        return JsonResponse({'results': []}, status=403)
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return JsonResponse({'results': []})
    files = TransactionFile.objects.filter(
        Q(file_number__icontains=q) | Q(address__icontains=q) | Q(city__icontains=q)
        | Q(agent__first_name__icontains=q) | Q(agent__last_name__icontains=q)
        | Q(buyer_agent__first_name__icontains=q) | Q(buyer_agent__last_name__icontains=q)
        | Q(seller_agent__first_name__icontains=q) | Q(seller_agent__last_name__icontains=q)
        | Q(agent_assignments__agent__first_name__icontains=q)
        | Q(agent_assignments__agent__last_name__icontains=q)
    ).exclude(status='void').distinct().order_by('file_number')[:8]
    return JsonResponse({'results': [{
        'pk': file.pk,
        'file_number': file.file_number,
        'address': file.address,
        'status': file.get_status_display(),
        'url': reverse('file_detail', kwargs={'pk': file.pk}),
    } for file in files]})


@never_cache
@require_GET
def address_suggestions(request):
    """Local Winnipeg suggestions plus only the saved records visible to this user."""
    if not request.user.is_authenticated or request.user.role not in {'admin', 'agent'}:
        return JsonResponse({'results': []}, status=403)
    q = ' '.join(request.GET.get('q', '').split())
    if not 3 <= len(q) <= 300:
        return JsonResponse({'results': []})
    if _is_admin(request):
        files_qs = TransactionFile.objects.all()
        contacts_qs = Contact.objects.all()
    else:
        from contacts.models import FileContact
        from transactions.services import files_for_user
        files_qs = files_for_user(request.user)
        contact_ids = FileContact.objects.filter(
            file__in=files_for_user(request.user),
        ).values_list('contact_id', flat=True)
        contacts_qs = Contact.objects.filter(pk__in=contact_ids)

    files_qs = files_qs.exclude(status='void')
    file_rows = files_qs.filter(
        Q(address__icontains=q) | Q(city__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(address='').values('address', 'city', 'postal_code')[:10]
    contact_rows = contacts_qs.filter(
        Q(address__icontains=q) | Q(city__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(address='').values(
        'address', 'city', 'province', 'postal_code', 'country'
    )[:10]

    rows = [dict(row) for row in list(file_rows) + list(contact_rows)]
    if request.user.role == 'agent':
        from crm.models import CrmContact
        rows.extend(mailing_fields(address) for address in CrmContact.objects.filter(
            agent__user=request.user, voided_at=None, archived_at=None, address__icontains=q,
        ).values_list('address', flat=True)[:10])
    rows.sort(key=lambda row: bool(row.get('postal_code')), reverse=True)

    # One suggestion per address. File rows carry no province/country, so a
    # later saved contact for the same address fills in whatever is missing.
    by_key = {}
    for row in rows:
        address = (row.get('address') or '').strip()
        city = (row.get('city') or '').strip()
        postal_code = (row.get('postal_code') or '').strip()
        key = (' '.join(address.split()).casefold(), city.casefold(), postal_code.casefold())
        if not address:
            continue
        province = (row.get('province') or '').strip()
        country = (row.get('country') or '').strip()
        if key in by_key:
            existing = by_key[key]
            existing['province'] = existing['province'] or province
            existing['country'] = existing['country'] or country
            continue
        if len(by_key) >= 10:
            continue
        by_key[key] = {
            'address': address,
            'city': city,
            'province': province,
            'postal_code': postal_code,
            'country': country,
        }

    def find_saved(addresses):
        # Use the same file/contact permissions as the visible suggestions.
        # Narrow the query here, then require the exact unit and street in address_options.
        prefixes = {f'{number} {street[:2]}' for _, number, street in addresses if number and street}
        if not prefixes:
            return
        candidates = Q()
        for prefix in prefixes:
            candidates |= Q(address__icontains=prefix)
        for source in (files_qs, contacts_qs):
            yield from source.filter(candidates, city__iexact='Winnipeg').exclude(
                postal_code='',
            ).order_by().values('address', 'city', 'postal_code').distinct()

    public = manitoba_addresses(q, winnipeg_only=True)
    code = q.upper().replace(' ', '')
    if POSTAL_CODE.fullmatch(code) and len(public) < 10:
        # Recheck the register in case a newer snapshot now supplies its own code.
        for address in ConfirmedPostalCode.objects.filter(
            postal_code=f'{code[:3]} {code[3:]}',
        ).values_list('address', flat=True)[:10]:
            if row := winnipeg_gap(address):
                public.append(row)

    gaps = [row for row in public if not row['postal_code']]
    if gaps:
        confirmed = dict(ConfirmedPostalCode.objects.filter(
            address__in=[row['address'] for row in gaps],
        ).values_list('address', 'postal_code'))
        for row in gaps:
            row['postal_code'] = confirmed.get(row['address'], '')
            if _is_admin(request):
                # Keep the original value separate from any permitted saved or pasted code.
                row['confirmed_code'] = row['postal_code']
    options = address_options(q, list(by_key.values()), find_saved=find_saved, public=public)
    if request.GET.get('exact') == '1':
        match = exact_winnipeg_match(q, options['results'])
        return JsonResponse({'results': [match] if match else []})
    if not public and not any(row['city'] for row in options['results']):
        if street := winnipeg_street_match(q):
            options['results'] = [street]
    return JsonResponse(options)


@never_cache
@require_POST
def confirm_postal_code(request):
    if not _is_admin(request):
        return JsonResponse({}, status=403)
    address = request.POST.get('address', '').strip()
    code = request.POST.get('postal_code', '').strip().upper().replace(' ', '')
    if (request.POST.get('city', '').strip().casefold() != 'winnipeg'
            or not POSTAL_CODE.fullmatch(code) or not 3 <= len(address) <= 300
            or not winnipeg_gap(address)):
        return JsonResponse({'error': 'Select a Winnipeg address missing a postal code and check the code.'}, status=400)

    formatted = f'{code[:3]} {code[3:]}'
    with transaction.atomic():
        entry, created = ConfirmedPostalCode.objects.get_or_create(
            address=address, defaults={'postal_code': formatted, 'confirmed_by': request.user},
        )
        if not created:
            if entry.postal_code == formatted:
                return JsonResponse({'postal_code': formatted})
            if entry.postal_code != request.POST.get('previous_code'):
                return JsonResponse({'error': 'The office changed this code. Select the address again.'}, status=409)
            entry.postal_code = formatted
            entry.confirmed_by = request.user
            entry.save()
        AuditLog.record(request.user, 'postal_code_confirmed', 'ConfirmedPostalCode', entry.pk,
                        'Confirmed Winnipeg postal code for future searches.')
    return JsonResponse({'postal_code': formatted})


class OverviewView(AdminRequiredMixin, TemplateView):
    template_name = 'core/overview.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        files = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        ).prefetch_related('agent_assignments__agent__user').filter(
            review_status='approved',
        ).exclude(status='void')
        status_labels = [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        counts = {choice: files.filter(status=choice).count()
                  for choice, _ in status_labels}
        context['status_counts'] = counts
        context['status_labels'] = status_labels
        context['finalized_count'] = counts.get('active', 0)
        context['total_files'] = files.count()
        context['today'] = timezone.localdate()
        context['recent_files'] = files.order_by('-created_at', '-pk')[:8]
        context['pending_agent_submissions'] = list(
            pending_agent_review_queryset()
            .select_related('created_by', 'agent__user', 'created_by__agent_profile')
            .order_by('-submitted_at', '-updated_at', '-pk')
        )
        from transactions.models import TrustPayout
        context['outstanding_cheques'] = TrustPayout.pending_cheques().exclude(
            file__status='void'
        ).select_related('file').order_by('cheque_date', 'pk')
        context['pending_agent_count'] = pending_agent_review_queryset().count()
        today = timezone.localdate()
        active_office_files = files.exclude(status__in=['void', 'cancelled'])
        context['upcoming_possessions'] = list(
            active_office_files.filter(possession_date__gte=today)
            .select_related('agent__user')
            .order_by('possession_date', 'pk')[:8]
        )
        context['upcoming_payouts'] = list(
            active_office_files.filter(
                Q(payout_date__gte=today) |
                Q(payout_date__lt=today, payout_approval__approved_at__isnull=False),
                completed_at__isnull=True,
            ).exclude(agent_payouts__kind='payout')
            .select_related('agent__user')
            .order_by('payout_date', 'pk')[:8]
        )
        upcoming_items = []
        for item in context['upcoming_possessions']:
            upcoming_items.append({
                'kind': 'Possession',
                'kind_key': 'possession',
                'date': item.possession_date,
                'file': item,
            })
        for item in context['upcoming_payouts']:
            upcoming_items.append({
                'kind': 'Payout',
                'kind_key': 'payout',
                'date': item.payout_date,
                'file': item,
            })
        upcoming_items.sort(key=lambda row: (
            row['date'], 0 if row['kind_key'] == 'possession' else 1, row['file'].pk,
        ))
        context['upcoming_items'] = upcoming_items[:8]
        events = month_events(self.request.user)
        context['this_month_events'] = events
        context['this_month_counts'] = month_event_counts(events)
        return context


class ReportsHomeView(AdminRequiredMixin, TemplateView):
    """Administrator-only landing page listing the available reports."""

    template_name = 'reports/home.html'


def _report_export_format(request):
    raw_export = (request.GET.get('export') or '').strip().lower()
    requested = (request.GET.get('format') or request.GET.get('export_format') or '').strip().lower()
    if raw_export in {'csv', 'xlsx', 'excel', 'pdf'}:
        return raw_export
    if raw_export.endswith('_xlsx') or raw_export.endswith('_excel'):
        return 'xlsx'
    if raw_export.endswith('_pdf'):
        return 'pdf'
    if raw_export.endswith('_csv'):
        return 'csv'
    if requested in {'xlsx', 'excel'}:
        return 'xlsx'
    if requested in {'pdf', 'csv'}:
        return requested
    if raw_export in {
        'receipts', 'disbursements', 'adjustments', 'adjustments_journal',
        'outstanding', 'late_deposits', 'stale_balances', 'trial_balance',
        'year_end', 'year_end_zip',
    }:
        return 'csv'
    return ''


def _report_export_name(request):
    raw = (request.GET.get('export') or '').strip().lower()
    for suffix in ('_xlsx', '_excel', '_pdf', '_csv'):
        if raw.endswith(suffix):
            return raw[:-len(suffix)]
    return raw


def _money_export(cents):
    return str(from_cents(cents or 0))


def _account_ledger_export_rows(context):
    headers = [
        'Transaction date', 'File number', 'Property address', 'Reference number',
        'Payer / payee', 'Description', 'Money in / CR', 'Money out / DR',
        'Running balance',
    ]
    rows = []
    for group in context.get('groups', []):
        if group['opening_cents']:
            rows.append([
                '', group['trade_number'], group['address'], '', '', 'Opening balance',
                '', '', _money_export(group['opening_cents']),
            ])
        for entry in group.get('rows', []):
            source = entry.get('entry')
            reference = getattr(source, 'reference', '') if source is not None else ''
            payer_payee = ''
            if source is not None:
                payer_payee = trust_entry_payer_display(source)
            rows.append([
                entry['date'].isoformat() if entry.get('date') else '',
                group.get('trade_number', ''),
                group.get('address', ''),
                reference,
                payer_payee,
                entry.get('particulars', ''),
                _money_export(entry.get('credit_cents')) if entry.get('credit_cents') else '',
                _money_export(entry.get('debit_cents')) if entry.get('debit_cents') else '',
                _money_export(entry.get('balance_cents')),
            ])
    return headers, rows


class TrustAccountReportView(AdminRequiredMixin, TemplateView):
    """Administrator-only trust account report grouped by transaction file."""

    template_name = 'reports/trust_account_report.html'

    def _context(self):
        search = (self.request.GET.get('q') or '').strip()
        date_from_raw = (self.request.GET.get('date_from') or '').strip()
        date_to_raw = (self.request.GET.get('date_to') or '').strip()
        date_from, _ = _parse_report_date(date_from_raw, None)
        date_to, _ = _parse_report_date(date_to_raw, None)
        date_error = ''
        if date_from_raw and date_from is None:
            date_error = f'"{date_from_raw}" is not a valid From date.'
        elif date_to_raw and date_to is None:
            date_error = f'"{date_to_raw}" is not a valid To date.'
        elif date_from and date_to and date_from > date_to:
            date_error = 'The From date must be on or before the To date.'
        if date_error:
            date_from = date_to = None
        has_date_filter = bool(date_from or date_to)
        if date_from and date_to:
            summary = f"{date_from:%b} {date_from.day}, {date_from.year} – {date_to:%b} {date_to.day}, {date_to.year}"
        elif date_from:
            summary = f"From {date_from:%b} {date_from.day}, {date_from.year}"
        elif date_to:
            summary = f"Up to {date_to:%b} {date_to.day}, {date_to.year}"
        else:
            summary = ''
        context = {
            'q': search,
            'date_from': date_from,
            'date_to': date_to,
            'date_from_value': date_from_raw,
            'date_to_value': date_to_raw,
            'date_error': date_error,
            'has_date_filter': has_date_filter,
            'date_filter_summary': summary,
            'show_date_range': True,
            'date_clear_query': urlencode({'q': search}) if search else '',
        }
        context.update(trust_account_report(
            search, date_from=date_from, date_to=date_to,
        ))
        # The trade ledger and its exports share the client's deposit wording.
        for group in context['groups']:
            for row in group['rows']:
                if row.get('kind') != 'deposit' or not row['credit_cents']:
                    continue
                deposit = row['entry']
                payer = trust_entry_payer_display(deposit)
                if payer and not deposit.reverses_payout_id:
                    row['particulars'] = f"Rec'd deposit from {payer}"
                    row['named_deposit'] = True
        return context

    def get(self, request, *args, **kwargs):
        export_format = _report_export_format(request)
        if export_format:
            context = self._context()
            if context['date_error']:
                return HttpResponse(context['date_error'], content_type='text/plain', status=400)
            headers, rows = _account_ledger_export_rows(context)
            filename = f'trust-ledger-by-trade.{export_format}'
            if export_format == 'xlsx':
                return xlsx_response(filename, 'Trust Ledger', headers, rows)
            if export_format == 'pdf':
                return pdf_response(
                    filename, 'Trust Ledger by Trade', headers, rows,
                    subtitle=context.get('date_filter_summary', ''),
                )
            return csv_response(filename, headers, rows)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._context())
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            context['update_links'] = True
            return render(self.request, 'reports/partials/trust_results.html', context)
        return super().render_to_response(context, **response_kwargs)


def _truthy(value) -> bool:
    return str(value or '').strip().lower() in {'1', 'true', 'on', 'yes'}


def _trial_balance_query(as_of, search, include_zero, only_negative) -> str:
    params = {'as_of': as_of.isoformat()}
    if search:
        params['q'] = search
    if include_zero:
        params['include_zero'] = '1'
    if only_negative:
        params['only_negative'] = '1'
    return urlencode(params)


def _trial_balance_context(request) -> dict:
    as_of, date_error = parse_as_of(request.GET.get('as_of'))
    search = (request.GET.get('q') or '').strip()
    include_zero = _truthy(request.GET.get('include_zero'))
    only_negative = _truthy(request.GET.get('only_negative'))

    context = {
        'as_of': as_of,
        'date_error': date_error,
        'q': search,
        'include_zero': include_zero,
        'only_negative': only_negative,
        'prev_as_of': shift_month(as_of, -1),
        'next_as_of': shift_month(as_of, 1),
        'generated_at': timezone.localtime(),
    }
    context.update(trust_ledger_trial_balance(
        as_of=as_of,
        search=search,
        include_zero=include_zero,
        only_negative=only_negative,
    ))
    current_query = _trial_balance_query(as_of, search, include_zero, only_negative)
    context['current_query'] = current_query
    context['print_query'] = current_query
    context['prev_query'] = _trial_balance_query(
        context['prev_as_of'], search, include_zero, only_negative,
    )
    context['next_query'] = _trial_balance_query(
        context['next_as_of'], search, include_zero, only_negative,
    )
    return context


def _trial_balance_export_rows(context):
    headers = [
        'As of date', 'File number', 'Property address', 'Agent',
        'Debit balance', 'Credit balance', 'Net balance',
    ]
    rows = []
    for row in context.get('rows', []):
        rows.append([
            context['as_of'].isoformat() if context.get('as_of') else '',
            row.get('trade_number', ''),
            row.get('address', ''),
            row.get('agent', ''),
            _money_export(row.get('debit_cents')),
            _money_export(row.get('credit_cents')),
            _money_export(row.get('balance_cents')),
        ])
    rows.append([
        '', 'BROKERAGE TOTAL', '', '',
        _money_export(context.get('displayed_debit_total_cents')),
        _money_export(context.get('displayed_credit_total_cents')),
        _money_export(context.get('displayed_total_cents')),
    ])
    return headers, rows


class TrustTrialBalanceView(AdminRequiredMixin, TemplateView):
    """Per-file trust balances as of a selected date, administrator only."""

    template_name = 'reports/trial_balance.html'

    def get(self, request, *args, **kwargs):
        export_format = _report_export_format(request)
        if export_format:
            context = _trial_balance_context(request)
            if context['date_error']:
                return HttpResponse(context['date_error'], content_type='text/plain', status=400)
            headers, rows = _trial_balance_export_rows(context)
            filename = f"trust-trial-balance-{context['as_of'].isoformat()}.{export_format}"
            if export_format == 'xlsx':
                return xlsx_response(filename, 'Trial Balance', headers, rows)
            if export_format == 'pdf':
                return pdf_response(
                    filename, 'Trust Ledger Trial Balance', headers, rows,
                    subtitle=f"As of {context['as_of']:%B} {context['as_of'].day}, {context['as_of'].year}",
                )
            return csv_response(filename, headers, rows)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_trial_balance_context(self.request))
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            context['update_links'] = True
            return render(
                self.request,
                'reports/partials/trial_balance_results.html',
                context,
            )
        return super().render_to_response(context, **response_kwargs)


class TrustTrialBalancePrintView(AdminRequiredMixin, TemplateView):
    """Printable / save-as-PDF version using the same balances."""

    template_name = 'reports/trial_balance_print.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_trial_balance_context(self.request))
        return context


def _month_end_for(value):
    from calendar import monthrange
    return date(value.year, value.month, monthrange(value.year, value.month)[1])


def _plain_cents(cents):
    if cents is None:
        return '—'
    amount = from_cents(cents)
    if amount < 0:
        return f'-${abs(amount):,.2f}'
    return f'${amount:,.2f}'


def _build_reconciliation_rows(today):
    reconciliations = list(
        QuickBooksReconciliation.objects.select_related(
            'uploaded_by', 'reviewed_by',
        ).order_by('-month_end')[:24]
    )
    rows = []
    for recon in reconciliations:
        actual = actual_portal_trust_balance_cents(recon.month_end)
        difference = recon.difference_for_portal(actual)
        current_fingerprint = ledger_fingerprint(recon.month_end)
        status_code = recon.status_for(actual, current_fingerprint)
        history_items = list(
            QuickBooksReconciliationHistory.objects.select_related(
                'replaced_by', 'reviewed_by',
            ).filter(month_end=recon.month_end).order_by('-created_at', '-pk')[:10]
        )
        history_count = len(history_items)
        rows.append({
            'recon': recon,
            'month_end': recon.month_end,
            'actual_portal_cents': actual,
            'stored_portal_cents': recon.trial_balance_cents,
            'quickbooks_cents': recon.trust_account_balance_cents,
            'difference_cents': difference,
            'status_code': status_code,
            'status_label': recon.status_label_for(actual, current_fingerprint),
            'stored_mismatch': (
                recon.trial_balance_cents is not None
                and recon.trial_balance_cents != actual
            ),
            'fingerprint_version_outdated': bool(
                recon.ledger_fingerprint
                and recon.ledger_fingerprint_version != LEDGER_FINGERPRINT_VERSION
            ),
            'ledger_changed': bool(
                recon.ledger_fingerprint
                and recon.ledger_fingerprint_version == LEDGER_FINGERPRINT_VERSION
                and recon.ledger_fingerprint != current_fingerprint
            ),
            'legacy_metadata': bool(
                not recon.ledger_fingerprint
                or recon.ledger_fingerprint_version != LEDGER_FINGERPRINT_VERSION
                or not recon.reviewed_by_id
                or not recon.reviewed_at
            ),
            'has_evidence': bool(recon.uploaded_file),
            'history_count': history_count,
            'history_items': history_items,
            'reviewed_by': recon.reviewed_by,
            'reviewed_at': recon.reviewed_at,
        })
    return rows


def _build_month_end_statuses(today, recon_rows):
    recon_by_month = {row['month_end']: row for row in recon_rows}
    months = set(recon_by_month)
    locks = list(
        TrustPeriodLock.objects.select_related('locked_by', 'unlocked_by')
        .order_by('-month_end', '-pk')[:60]
    )
    months.update(lock.month_end for lock in locks)
    current_month_end = date(
        today.year, today.month,
        __import__('calendar').monthrange(today.year, today.month)[1],
    )
    months.add(current_month_end)
    # Include the previous 12 month-ends so missing reconciliation is visible.
    cursor = today.replace(day=1) - timedelta(days=1)
    for _ in range(12):
        months.add(cursor)
        cursor = cursor.replace(day=1) - timedelta(days=1)
    lock_by_month = {}
    for lock in locks:
        lock_by_month.setdefault(lock.month_end, []).append(lock)
    rows = []
    for month_end in sorted(months, reverse=True)[:24]:
        month_start = date(month_end.year, month_end.month, 1)
        if month_end < today:
            period_state = 'previous'
        elif month_start <= today <= month_end:
            period_state = 'current'
        else:
            period_state = 'future'
        actual = actual_portal_trust_balance_cents(month_end)
        recon_row = recon_by_month.get(month_end)
        month_locks = lock_by_month.get(month_end, [])
        active_lock = next((lock for lock in month_locks if lock.is_locked), None)
        latest_lock = month_locks[0] if month_locks else None
        status_label = 'Reconciliation Required'
        if period_state == 'current':
            status_label = 'In progress'
        elif period_state == 'future':
            status_label = 'Not due yet'
        elif active_lock is not None:
            status_label = 'Locked'
        elif recon_row is None:
            status_label = 'Reconciliation Required'
        else:
            code = recon_row['status_code']
            if code == 'Reconciled':
                status_label = 'Ready to Lock' if month_end < today else 'In progress'
            elif code == 'Discrepancy':
                status_label = 'Discrepancy'
            elif code == 'Supporting Document Required':
                status_label = 'Supporting Document Required'
            elif code == 'Incomplete':
                status_label = 'Incomplete'
            elif code == 'Review Required':
                status_label = (
                    'Unlocked — Review Required'
                    if latest_lock is not None and not latest_lock.is_locked
                    else 'Review Required'
                )
            else:
                status_label = 'Reconciliation Required'
        rows.append({
            'month_end': month_end,
            'period_state': period_state,
            'period_status': {
                'previous': 'Previous completed month',
                'current': 'In progress',
                'future': 'Not due yet',
            }[period_state],
            'actual_portal_cents': actual,
            'quickbooks_cents': (
                recon_row['quickbooks_cents'] if recon_row else None
            ),
            'difference_cents': (
                recon_row['difference_cents'] if recon_row else None
            ),
            'reconciliation_status': (
                recon_row['status_label'] if recon_row else 'No reconciliation record'
            ),
            'recon_row': recon_row,
            'has_evidence': recon_row['has_evidence'] if recon_row else False,
            'reviewed_by': recon_row['reviewed_by'] if recon_row else None,
            'reviewed_at': recon_row['reviewed_at'] if recon_row else None,
            'status_label': status_label,
            'active_lock': active_lock,
            'latest_lock': latest_lock,
            'locked_by': active_lock.locked_by if active_lock else None,
            'locked_at': active_lock.locked_at if active_lock else None,
            'unlocked_by': (
                latest_lock.unlocked_by
                if latest_lock is not None and not latest_lock.is_locked else None
            ),
            'unlocked_at': (
                latest_lock.unlocked_at
                if latest_lock is not None and not latest_lock.is_locked else None
            ),
            'unlock_reason': (
                latest_lock.unlock_reason
                if latest_lock is not None and not latest_lock.is_locked else ''
            ),
            'month_ended': period_state == 'previous',
        })
    return rows


def _build_holiday_warnings(today):
    holidays = list(BusinessHoliday.objects.all())
    reviews = {
        review.year: review for review in BusinessHolidayCalendarReview.objects.select_related(
            'reviewed_by',
        ).all()
    }
    years = sorted({holiday.date.year for holiday in holidays}
                   | {holiday.observed_date.year for holiday in holidays if holiday.observed_date}
                   | {today.year, today.year + 1})
    holiday_years = []
    for year in years:
        year_holidays = [
            holiday for holiday in holidays
            if holiday.date.year == year
            or (holiday.observed_date and holiday.observed_date.year == year)
        ]
        confirmed_count = sum(1 for holiday in year_holidays if holiday.confirmed)
        unconfirmed_count = sum(1 for holiday in year_holidays if not holiday.confirmed)
        review = reviews.get(year)
        holiday_years.append({
            'year': year,
            'holidays': year_holidays,
            'confirmed_count': confirmed_count,
            'unconfirmed_count': unconfirmed_count,
            'reviewed': review is not None,
            'reviewed_by': review.reviewed_by if review else None,
            'reviewed_at': review.reviewed_at if review else None,
            'review_notes': review.notes if review else '',
            'complete': bool(review and confirmed_count),
        })
    return holidays, holiday_configuration_warnings(today), holiday_years


def _compliance_report_context(request):
    today = timezone.localdate()
    fy_start, fy_end = fiscal_year_bounds(today)
    fy_end_raw = (request.GET.get('fy_end') or '').strip()
    year_end_date = parse_date(fy_end_raw) if fy_end_raw else fy_end
    if year_end_date is None:
        year_end_date = fy_end
    if year_end_date.month != 5:
        year_end_date = date(year_end_date.year, 5, 31)
    selected_fy_start, selected_fy_end = fiscal_year_bounds(year_end_date)
    date_from_raw = (request.GET.get('date_from') or '').strip()
    date_to_raw = (request.GET.get('date_to') or '').strip()
    date_from = parse_date(date_from_raw) if date_from_raw else selected_fy_start
    date_to = parse_date(date_to_raw) if date_to_raw else selected_fy_end
    date_error = ''
    if date_from_raw and date_from is None:
        date_error = 'Enter a valid From date.'
    if date_to_raw and date_to is None:
        date_error = 'Enter a valid To date.'
    if not date_error and date_from and date_to and date_from > date_to:
        date_error = 'The From date must be on or before the To date.'
    if date_error:
        date_from, date_to = selected_fy_start, selected_fy_end
    default_stale_days = BusinessConfig.get_singleton().trust_stale_days or 90
    try:
        raw_stale = request.GET.get('stale_days')
        stale_days = max(1, int(raw_stale)) if raw_stale else default_stale_days
    except (TypeError, ValueError):
        stale_days = default_stale_days
    as_of_date = date_to if date_to_raw else today
    reconciliation_rows = _build_reconciliation_rows(today)
    month_end_statuses = _build_month_end_statuses(today, reconciliation_rows)
    holidays, holiday_warnings, holiday_years = _build_holiday_warnings(today)
    configuration_warnings = (
        holiday_warnings + reconciliation_configuration_warnings()
    )
    migration_reviews = list(
        TrustMigrationReview.objects.select_related(
            'approved_by', 'created_by',
        )[:12]
    )
    migration_review_rows = []
    for review in migration_reviews:
        current_portal = review.current_portal_balance_cents()
        current_fingerprint = review.current_ledger_fingerprint()
        migration_review_rows.append({
            'review': review,
            'current_portal_cents': current_portal,
            'current_difference_cents': review.current_difference_cents(),
            'current_status': review.approved_status,
            'fingerprint_version_outdated': bool(
                review.ledger_fingerprint
                and review.ledger_fingerprint_version != LEDGER_FINGERPRINT_VERSION
            ),
            'ledger_changed': bool(
                review.ledger_fingerprint
                and review.ledger_fingerprint_version == LEDGER_FINGERPRINT_VERSION
                and review.ledger_fingerprint != current_fingerprint
            ),
            'legacy_fingerprint_missing': review.approved and not review.ledger_fingerprint,
        })
    deadline_entries = []
    for entry in list(
        TrustDeposit.objects.select_related('file').filter(
            date_received__isnull=False,
        ).order_by('-date_received', '-pk')[:10]
    ) + list(
        TrustBalancePayment.objects.select_related('file').filter(
            date_received__isnull=False,
        ).order_by('-date_received', '-pk')[:10]
    ):
        info = entry_deadline_info(entry)
        deadline_entries.append({
            'kind': 'deposit' if isinstance(entry, TrustDeposit) else 'balance',
            'entry': entry,
            'file': entry.file,
            'info': info,
        })
    listing_deadline_profiles = list(
        TrustFileProfile.objects.select_related('file').filter(
            acceptance_date__isnull=False,
        ).order_by('-acceptance_date', '-pk')[:10]
    )
    default_recon_month_end = today.replace(day=1) - timedelta(days=1)
    portal_preview = actual_portal_trust_balance_cents(default_recon_month_end)
    migration_preview = actual_portal_trust_balance_cents(today)
    receipts = receipts_journal(date_from, date_to)
    disbursements = disbursements_journal(date_from, date_to, as_of=date_to)
    adjustments = adjustments_journal(date_from, date_to, as_of=date_to)
    journal_recon = journal_reconciliation(
        date_from, date_to, as_of=date_to,
        receipts=receipts, disbursements=disbursements, adjustments=adjustments,
    )
    return {
        'date_from': date_from,
        'date_to': date_to,
        'date_from_value': request_value(request, 'date_from', date_from),
        'date_to_value': request_value(request, 'date_to', date_to),
        'fy_end_value': year_end_date.isoformat(),
        'date_error': date_error,
        'stale_days': stale_days,
        'fiscal_start': selected_fy_start,
        'fiscal_end': selected_fy_end,
        'receipts': receipts,
        'disbursements': disbursements,
        'adjustments': adjustments,
        'journal_reconciliation': journal_recon,
        'outstanding': outstanding_items(as_of=as_of_date),
        'late_deposits': late_deposits(date_from, date_to, as_of=as_of_date),
        'stale_balances': stale_balances(days=stale_days, as_of=as_of_date),
        'year_end': year_end_package(year_end_date, today=today),
        'period_locks': TrustPeriodLock.objects.select_related('locked_by', 'unlocked_by')[:24],
        'month_end_statuses': month_end_statuses,
        'holidays': holidays[:120],
        'holiday_years': holiday_years,
        'deadline_entries': deadline_entries,
        'listing_deadline_profiles': listing_deadline_profiles,
        'holiday_warnings': holiday_warnings,
        'configuration_warnings': configuration_warnings,
        'reconciliations': (
            [row['recon'] for row in reconciliation_rows]
        ),
        'reconciliation_rows': reconciliation_rows,
        'migration_reviews': migration_reviews,
        'migration_review_rows': migration_review_rows,
        'default_recon_month_end': default_recon_month_end,
        'default_recon_month_value': default_recon_month_end.strftime('%Y-%m'),
        'portal_balance_preview_cents': portal_preview,
        'portal_balance_preview': _plain_cents(portal_preview),
        'migration_portal_preview_cents': migration_preview,
        'migration_portal_preview': _plain_cents(migration_preview),
        'reconciliation_years': range(today.year + 1, today.year - 6, -1),
        'today': today,
    }


def _receipts_export_table(context):
    headers = [
        'Date deposited', 'Receipt number', 'File number', 'Property address',
        'Payer', 'Method', 'Reference', 'Amount', 'Status',
        'Reversal information', 'Classification',
    ]
    rows = []
    for row in context['receipts']['rows']:
        reversal = ''
        if row.get('is_reversal'):
            reversal = f"Reversal credit for payout #{row.get('reversal_of') or ''}".strip()
        rows.append([
            row['date'].isoformat() if row.get('date') else '',
            row.get('receipt_no') or '',
            row['file_number'],
            row.get('property_address', ''),
            row.get('payer', ''),
            row.get('method', ''),
            row.get('reference', ''),
            _money_export(row.get('amount_cents')),
            row.get('status', ''),
            reversal,
            row.get('classification', ''),
        ])
    return headers, rows


def _disbursements_export_table(context):
    headers = [
        'Date issued', 'Cheque / reference number', 'File number',
        'Property address', 'Payee', 'Purpose', 'Method', 'Amount',
        'Clearance status', 'Classification', 'Gap note',
    ]
    rows = []
    for row in context['disbursements']['rows']:
        rows.append([
            row['date'].isoformat() if row.get('date') else '',
            row.get('reference', ''),
            row['file_number'],
            row.get('property_address', ''),
            row.get('payee', ''),
            row.get('purpose', ''),
            row.get('method', ''),
            _money_export(row.get('amount_cents')),
            row.get('clearance_status', ''),
            row.get('classification', ''),
            'Possible gap - verify' if row.get('gap_before') else '',
        ])
    return headers, rows


def _outstanding_export_table(context):
    headers = [
        'Category', 'File number', 'Address', 'Kind', 'Date', 'Amount',
        'Reference',
    ]
    rows = []
    for category, key in (
        ('Received but not deposited', 'undeposited'),
        ('Deposited but not cleared', 'uncleared_deposits'),
        ('Issued but not cleared', 'uncleared_payouts'),
    ):
        for row in context['outstanding'][key]:
            rows.append([
                category,
                row['file'].file_number,
                row['file'].address,
                row['kind'],
                row['date'].isoformat() if row.get('date') else '',
                _money_export(row.get('amount_cents')),
                row.get('reference', ''),
            ])
    return headers, rows


def _late_deposit_export_table(context):
    headers = [
        'File number', 'Property address', 'Payer', 'Amount', 'Date received',
        'Expected deposit deadline', 'Actual deposit date', 'Days late',
        'Explanation', 'Administrator', 'Status',
    ]
    rows = []
    for row in context['late_deposits']['rows']:
        rows.append([
            row['file_number'], row.get('address', ''), row.get('payer', ''),
            _money_export(row.get('amount_cents')),
            row['date_received'].isoformat() if row.get('date_received') else '',
            row['deadline'].isoformat() if row.get('deadline') else '',
            row['date_deposited'].isoformat() if row.get('date_deposited') else '',
            row.get('days_late', ''), row.get('note', ''),
            row.get('administrator', ''), 'Deposited late',
        ])
    for row in context['late_deposits'].get('pending_overdue', []):
        rows.append([
            row['file_number'], row.get('address', ''), row.get('payer', ''),
            _money_export(row.get('amount_cents')),
            row['date_received'].isoformat() if row.get('date_received') else '',
            row['deadline'].isoformat() if row.get('deadline') else '',
            '', row.get('days_late', ''), row.get('note', ''),
            row.get('administrator', ''), 'Overdue pending deposit',
        ])
    return headers, rows


def _stale_export_table(context):
    headers = [
        'File number', 'Property address', 'Balance', 'Last financial activity',
        'Days inactive', 'Trust status',
    ]
    rows = [
        [
            row['file_number'], row['address'], _money_export(row['balance_cents']),
            row['last_activity'].isoformat() if row.get('last_activity') else '',
            row['days_inactive'], row.get('trust_status', ''),
        ]
        for row in context['stale_balances']['rows']
    ]
    return headers, rows


def _adjustments_export_table(context):
    headers = [
        'Effective date', 'File number', 'Property address',
        'Original entry reference', 'Adjustment type', 'Amount', 'Debit / credit',
        'Reason', 'Administrator', 'Created timestamp',
        'Related reversal or original entry', 'Classification',
    ]
    rows = []
    for row in context['adjustments']['rows']:
        rows.append([
            row['date'].isoformat() if row.get('date') else '',
            row['file_number'],
            row.get('property_address', ''),
            row.get('original_reference', ''),
            row.get('adjustment_type', ''),
            _money_export(row.get('signed_cents')),
            row.get('debit_credit', ''),
            row.get('reason', ''),
            row.get('administrator', ''),
            row['created_at'].isoformat() if row.get('created_at') else '',
            row.get('related_reversal', ''),
            'Negative adjustment',
        ])
    return headers, rows


def _compliance_export_response(request, context):
    raw_export = (request.GET.get('export') or '').strip().lower()
    export_name = _report_export_name(request)
    export_format = _report_export_format(request)
    if raw_export in {'csv', 'xlsx', 'excel', 'pdf'}:
        export_name = (request.GET.get('report') or 'receipts').strip().lower()
        export_format = _report_export_format(request)
    if export_format not in {'csv', 'xlsx', 'pdf'}:
        export_format = 'csv'
    tables = {
        'receipts': ('trust-receipts-journal', 'Receipts Journal', _receipts_export_table),
        'disbursements': ('trust-disbursements-journal', 'Disbursements Journal', _disbursements_export_table),
        'adjustments': ('trust-adjustments-journal', 'Adjustments and Corrections', _adjustments_export_table),
        'adjustments_journal': ('trust-adjustments-journal', 'Adjustments and Corrections', _adjustments_export_table),
        'outstanding': ('trust-outstanding-items', 'Outstanding Items', _outstanding_export_table),
        'late_deposits': ('trust-late-deposits', 'Late Deposits', _late_deposit_export_table),
        'stale_balances': ('trust-stale-balances', 'Stale Balances', _stale_export_table),
    }
    if export_name in {'year_end', 'year_end_zip'}:
        return _year_end_zip_response(context)
    if export_name == 'trial_balance':
        trial_context = _trial_balance_context(request)
        headers, rows = _trial_balance_export_rows(trial_context)
        base, title = 'trust-trial-balance', 'Trust Ledger Trial Balance'
    elif export_name in tables:
        base, title, builder = tables[export_name]
        headers, rows = builder(context)
    else:
        headers = ['Message']
        rows = [['Unknown export type requested.']]
        base, title = 'trust-report', 'Trust Report'
    filename = f'{base}.{export_format}'
    subtitle = f"{context['date_from']:%b} {context['date_from'].day}, {context['date_from'].year} – {context['date_to']:%b} {context['date_to'].day}, {context['date_to'].year}"
    if export_format == 'xlsx':
        return xlsx_response(filename, title, headers, rows)
    if export_format == 'pdf':
        return pdf_response(filename, title, headers, rows, subtitle=subtitle)
    return csv_response(filename, headers, rows)


def _year_end_zip_response(context):
    import io
    import zipfile
    from pathlib import Path as FilePath

    package = context['year_end']
    buffer = io.BytesIO()
    start = package['fiscal_year_start']
    end = package['fiscal_year_end']
    prefix = f'trust-year-end-{start.isoformat()}-to-{end.isoformat()}'
    package_context = {
        **context,
        'receipts': package.get('receipts') or {},
        'disbursements': package.get('disbursements') or {},
        'adjustments': package.get('adjustments') or {},
        'outstanding': package.get('outstanding') or {},
    }
    trial_headers = [
        'Month end', 'File number', 'Property address', 'Agent',
        'Debit balance', 'Credit balance', 'Net balance', 'Accounting period',
    ]
    trial_rows = []
    for item in package['trial_balances']:
        month_end = item['month_end']
        report = item['trial_balance']
        period_status = (
            'Not due yet — projected only'
            if item.get('period_state') == 'future'
            else (
                'In progress — not finalized'
                if item.get('period_state') == 'current'
                else 'Completed month'
            )
        )
        month_rows = []
        for row in report.get('rows', []):
            month_rows.append([
                month_end.isoformat(), row.get('trade_number', ''),
                row.get('address', ''), row.get('agent', ''),
                _money_export(row.get('debit_cents')),
                _money_export(row.get('credit_cents')),
                _money_export(row.get('balance_cents')),
                period_status,
            ])
        month_rows.append([
            month_end.isoformat(), 'BROKERAGE TOTAL', '', '', '', '',
            _money_export(report.get('displayed_total_cents')),
            period_status,
        ])
        trial_rows.extend(month_rows)
    receipts_headers, receipts_rows = _receipts_export_table(package_context)
    disb_headers, disb_rows = _disbursements_export_table(package_context)
    adjustments_headers, adjustments_rows = _adjustments_export_table(package_context)
    outstanding_headers, outstanding_rows = _outstanding_export_table(package_context)
    def _party_name(entry):
        if entry is None:
            return ''
        return trust_entry_payer_display(entry)

    ledger_rows = []
    for ledger in package.get('file_ledgers', []):
        opening = _money_export(ledger.get('opening_cents', 0))
        closing = _money_export(ledger.get('closing_cents', 0))
        if not ledger['rows']:
            ledger_rows.append([
                ledger['file_number'],
                ledger.get('property_address', ''),
                opening,
                '',
                'OPENING',
                _party_name(None),
                'Opening balance carried forward (no activity in fiscal year)',
                '',
                '',
                opening,
                closing,
            ])
            continue
        for row in ledger['rows']:
            source = row.get('entry')
            ledger_rows.append([
                ledger['file_number'],
                ledger.get('property_address', ''),
                opening,
                row['date'].isoformat() if row.get('date') else '',
                getattr(source, 'reference', '') if source is not None else '',
                _party_name(source),
                row.get('particulars', ''),
                _money_export(row.get('credit_cents')) if row.get('credit_cents') else '',
                _money_export(row.get('debit_cents')) if row.get('debit_cents') else '',
                _money_export(row.get('balance_cents')),
                closing,
            ])
    ledger_headers = [
        'File number', 'Property address', 'Opening balance', 'Transaction date',
        'Reference', 'Payer / payee', 'Description', 'Money in / CR',
        'Money out / DR', 'Running balance', 'Closing balance',
    ]
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            f'{prefix}/trial-balances.xlsx',
            build_xlsx_bytes('Trial Balances', trial_headers, trial_rows),
        )
        archive.writestr(
            f'{prefix}/trial-balances.csv',
            build_csv_bytes(trial_headers, trial_rows),
        )
        archive.writestr(
            f'{prefix}/trial-balances.pdf',
            build_pdf_bytes(
                'Year-End Trial Balances',
                trial_headers, trial_rows,
                subtitle=f'{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}',
            ),
        )
        for item in package['trial_balances']:
            month_end = item['month_end']
            report = item['trial_balance']
            period_status = (
                'Not due yet — projected only, not finalized'
                if item.get('period_state') == 'future'
                else (
                    'In progress — not finalized'
                    if item.get('period_state') == 'current'
                    else 'Completed month'
                )
            )
            month_rows = []
            for row in report.get('rows', []):
                month_rows.append([
                    row.get('trade_number', ''), row.get('address', ''),
                    row.get('agent', ''),
                    _money_export(row.get('debit_cents')),
                    _money_export(row.get('credit_cents')),
                    _money_export(row.get('balance_cents')),
                    period_status,
                ])
            month_headers = [
                'File number', 'Property address', 'Agent',
                'Debit balance', 'Credit balance', 'Net balance',
                'Accounting period',
            ]
            archive.writestr(
                f'{prefix}/month-end-trial-balances/{month_end.isoformat()}.csv',
                build_csv_bytes(month_headers, month_rows),
            )
        archive.writestr(
            f'{prefix}/receipts-journal.xlsx',
            build_xlsx_bytes('Receipts Journal', receipts_headers, receipts_rows),
        )
        archive.writestr(
            f'{prefix}/receipts-journal.csv',
            build_csv_bytes(receipts_headers, receipts_rows),
        )
        archive.writestr(
            f'{prefix}/receipts-journal.pdf',
            build_pdf_bytes('Receipts Journal', receipts_headers, receipts_rows),
        )
        archive.writestr(
            f'{prefix}/disbursements-journal.xlsx',
            build_xlsx_bytes('Disbursements Journal', disb_headers, disb_rows),
        )
        archive.writestr(
            f'{prefix}/disbursements-journal.csv',
            build_csv_bytes(disb_headers, disb_rows),
        )
        archive.writestr(
            f'{prefix}/disbursements-journal.pdf',
            build_pdf_bytes('Disbursements Journal', disb_headers, disb_rows),
        )
        archive.writestr(
            f'{prefix}/adjustments-journal.xlsx',
            build_xlsx_bytes(
                'Adjustments and Corrections', adjustments_headers, adjustments_rows,
            ),
        )
        archive.writestr(
            f'{prefix}/adjustments-journal.csv',
            build_csv_bytes(adjustments_headers, adjustments_rows),
        )
        archive.writestr(
            f'{prefix}/adjustments-journal.pdf',
            build_pdf_bytes(
                'Adjustments and Corrections', adjustments_headers, adjustments_rows,
            ),
        )
        journal_recon = package.get('journal_reconciliation') or {}
        journal_rows = [
            ['Opening balance', _money_export(journal_recon.get('opening_cents'))],
            ['Ordinary posted receipts', _money_export(journal_recon.get('ordinary_receipts_cents'))],
            ['Payout reversal credits (included in receipts)', _money_export(journal_recon.get('payout_reversal_credit_cents'))],
            ['Ordinary posted disbursements', _money_export(journal_recon.get('ordinary_disbursements_cents'))],
            ['Credit reversal debits (included in disbursements)', _money_export(journal_recon.get('credit_reversal_debits_cents'))],
            ['Signed adjustments', _money_export(journal_recon.get('adjustments_net_cents'))],
            ['Calculated closing balance', _money_export(journal_recon.get('calculated_closing_cents'))],
            ['Closing ledger balance', _money_export(journal_recon.get('ledger_closing_cents'))],
            ['Trial balance closing total', _money_export(journal_recon.get('trial_balance_closing_cents'))],
            ['Difference', _money_export(journal_recon.get('difference_cents'))],
            ['Internal ledger consistency', journal_recon.get('status_label', '')],
        ]
        archive.writestr(
            f'{prefix}/journal-reconciliation.csv',
            build_csv_bytes(['Reconciliation line', 'Amount / status'], journal_rows),
        )
        archive.writestr(
            f'{prefix}/outstanding-items.csv',
            build_csv_bytes(outstanding_headers, outstanding_rows),
        )
        archive.writestr(
            f'{prefix}/outstanding-items.pdf',
            build_pdf_bytes('Outstanding Items', outstanding_headers, outstanding_rows),
        )
        archive.writestr(
            f'{prefix}/file-ledgers.csv',
            build_csv_bytes(ledger_headers, ledger_rows),
        )
        for recon in package.get('reconciliations', []):
            if not recon.uploaded_file:
                continue
            try:
                with recon.uploaded_file.open('rb') as handle:
                    content = handle.read()
            except (FileNotFoundError, ValueError):
                continue
            name = FilePath(recon.uploaded_file.name).name
            archive.writestr(
                f'{prefix}/quickbooks-reconciliations/{recon.month_end.isoformat()}-{name}',
                content,
            )
        summary_rows = []
        completeness = package.get('reconciliation_completeness') or {}
        completeness_months = completeness.get('months') or []
        if completeness_months:
            for item in completeness_months:
                period_state = item.get('period_state', 'previous')
                if period_state == 'future':
                    portal_text = ''
                    quickbooks_text = ''
                    difference_text = ''
                    evidence_text = 'Not due yet'
                else:
                    portal_text = _money_export(item.get('actual_portal_cents'))
                    quickbooks_text = (
                        ''
                        if item.get('quickbooks_cents') is None
                        else _money_export(item.get('quickbooks_cents'))
                    )
                    difference_text = (
                        ''
                        if item.get('difference_cents') is None
                        else _money_export(item.get('difference_cents'))
                    )
                    evidence_text = (
                        'Evidence attached' if item.get('has_evidence')
                        else ('Not due yet' if period_state == 'current' else 'Evidence missing')
                    )
                summary_rows.append([
                    item['month_end'].isoformat(),
                    portal_text,
                    quickbooks_text,
                    difference_text,
                    evidence_text,
                    item.get('status', ''),
                ])
        else:
            for recon in package.get('reconciliations', []):
                actual = actual_portal_trust_balance_cents(recon.month_end)
                recon_status = recon.status_for(actual)
                summary_rows.append([
                    recon.month_end.isoformat(),
                    _money_export(actual),
                    _money_export(recon.trust_account_balance_cents),
                    _money_export(recon.difference_for_portal(actual)),
                    'Evidence attached' if recon.uploaded_file else 'Evidence missing',
                    recon_status,
                ])
        archive.writestr(
            f'{prefix}/reconciliation-summary.csv',
            build_csv_bytes(
                ['Month end', 'Portal trial balance', 'QuickBooks balance',
                 'Difference', 'Supporting evidence', 'Status'],
                summary_rows,
            ),
        )
        completeness_lines = [
            f"Year-end package completeness: {completeness.get('status_label') or 'In progress'}",
            f"QuickBooks reconciliation status: {completeness.get('quickbooks_status_label') or 'Not due yet'}",
        ]
        if completeness.get('fiscal_year_in_progress'):
            completeness_lines.append('Fiscal year in progress.')
        completeness_lines.extend(
            completeness.get('messages') or [
                'All twelve months are reconciled with supporting evidence attached.'
            ]
        )
        archive.writestr(
            f'{prefix}/year-end-completeness.txt',
            '\n'.join(completeness_lines),
        )
        migration_rows = [
            [
                review.cutover_date.isoformat(),
                _money_export(review.portal_trust_balance_cents),
                _money_export(review.quickbooks_trust_balance_cents),
                _money_export(review.difference_cents),
                review.unresolved_issues,
                review.approved_status,
                _money_export(review.current_portal_balance_cents()),
                _money_export(review.current_difference_cents()),
            ]
            for review in package.get('migration_reviews', [])
        ]
        archive.writestr(
            f'{prefix}/migration-review-summary.csv',
            build_csv_bytes(
                ['Cut-over date', 'Portal trust balance', 'QuickBooks trust balance',
                 'Difference', 'Unresolved issues', 'Approval status',
                 'Current calculated portal balance', 'Current discrepancy'],
                migration_rows,
            ),
        )
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{prefix}.zip"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


class TrustComplianceReportView(AdminRequiredMixin, TemplateView):
    """Administrator-only expanded trust reports and compliance workspace."""

    template_name = 'reports/trust_compliance.html'

    def get(self, request, *args, **kwargs):
        export_format = _report_export_format(request)
        raw_export = (request.GET.get('export') or '').strip().lower()
        if export_format:
            context = _compliance_report_context(request)
            # Keep old ?export=receipts without format as CSV, while allowing
            # explicit format=XLSX/PDF and suffix variants.
            if raw_export == 'year_end_zip':
                return _year_end_zip_response(context)
            return _compliance_export_response(request, context)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_compliance_report_context(self.request))
        return context


def request_value(request, key, fallback):
    value = (request.GET.get(key) or '').strip()
    if value:
        return value
    return fallback.isoformat() if fallback else ''


@require_POST
def trust_period_lock_update(request):
    if not _is_admin(request):
        return redirect('admin_login')
    raw = (request.POST.get('month') or '').strip()
    month_date = parse_date(raw if len(raw) == 10 else f'{raw}-01')
    if month_date is None:
        messages.error(request, 'Choose a valid month to lock or unlock.')
        return redirect('trust_compliance_report')
    action = request.POST.get('action')
    try:
        if action == 'unlock':
            unlock_period(month_date, actor=request.user, reason=request.POST.get('reason') or '')
            messages.success(request, f'Trust period {month_date:%B %Y} unlocked.')
        else:
            lock_period(month_date, actor=request.user)
            messages.success(request, f'Trust period {month_date:%B %Y} locked.')
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect('trust_compliance_report')


def _invalidate_holiday_reviews(*dates):
    years = {value.year for value in dates if value is not None}
    if years:
        BusinessHolidayCalendarReview.objects.filter(year__in=years).delete()


@require_POST
def trust_holiday_update(request):
    if not _is_admin(request):
        return redirect('admin_login')
    action = (request.POST.get('action') or 'add').strip()
    if action == 'review_year':
        try:
            year = int(request.POST.get('year') or 0)
        except (TypeError, ValueError):
            year = 0
        if year < 2000 or year > 2200:
            messages.error(request, 'Enter a valid calendar year.')
            return redirect('trust_compliance_report')
        confirmed_count = BusinessHoliday.objects.filter(
            date__year=year, confirmed=True,
        ).count()
        unconfirmed_count = BusinessHoliday.objects.filter(
            confirmed=False,
        ).filter(Q(date__year=year) | Q(observed_date__year=year)).count()
        if not confirmed_count:
            messages.error(
                request,
                f'Add and confirm the official holiday dates for {year} before marking the calendar reviewed.',
            )
            return redirect('trust_compliance_report')
        if unconfirmed_count:
            messages.error(
                request,
                f'Review and confirm or remove the {unconfirmed_count} unconfirmed '
                f'holiday candidate(s) for {year} before marking the calendar complete.',
            )
            return redirect('trust_compliance_report')
        review, created = BusinessHolidayCalendarReview.objects.update_or_create(
            year=year,
            defaults={
                'reviewed_by': request.user,
                'reviewed_at': timezone.now(),
                'notes': (request.POST.get('notes') or '').strip(),
            },
        )
        AuditLog.record(
            request.user,
            'Trust holiday calendar reviewed',
            'BusinessHolidayCalendarReview',
            review.pk,
            f'{year}: calendar reviewed and confirmed complete by administrator '
            f'({confirmed_count} confirmed holidays).',
        )
        messages.success(request, f'Business holiday calendar for {year} marked reviewed.')
        return redirect('trust_compliance_report')
    if action == 'delete':
        holiday = BusinessHoliday.objects.filter(pk=request.POST.get('holiday') or 0).first()
        if holiday is not None:
            label = f'{holiday.date} {holiday.name}'.strip()
            _invalidate_holiday_reviews(holiday.date, holiday.observed_date)
            holiday.delete()
            AuditLog.record(
                request.user, 'Trust business holiday removed', 'BusinessHoliday', '',
                f'Removed holiday {label}.',
            )
            messages.success(request, 'Business holiday removed.')
        else:
            messages.error(request, 'That holiday record was not found.')
        return redirect('trust_compliance_report')
    if action == 'confirm':
        holiday = BusinessHoliday.objects.filter(pk=request.POST.get('holiday') or 0).first()
        if holiday is None:
            messages.error(request, 'That holiday record was not found.')
        else:
            holiday.confirmed = True
            holiday.source = 'Administrator confirmed'
            holiday.save(update_fields=['confirmed', 'source'])
            _invalidate_holiday_reviews(holiday.date, holiday.observed_date)
            AuditLog.record(
                request.user, 'Trust business holiday confirmed', 'BusinessHoliday',
                holiday.pk, f'{holiday.date} {holiday.name}'.strip(),
            )
            messages.success(request, 'Business holiday confirmed for deadline calculations.')
        return redirect('trust_compliance_report')
    raw = (request.POST.get('date') or '').strip()
    holiday_date = parse_date(raw)
    if holiday_date is None:
        messages.error(request, 'Enter a valid holiday date.')
        return redirect('trust_compliance_report')
    raw_observed = (request.POST.get('observed_date') or '').strip()
    observed_date = parse_date(raw_observed) if raw_observed else None
    if raw_observed and observed_date is None:
        messages.error(request, 'Enter a valid observed holiday date.')
        return redirect('trust_compliance_report')
    existing = BusinessHoliday.objects.filter(date=holiday_date).first()
    if existing is None:
        holiday = BusinessHoliday.objects.create(
            date=holiday_date,
            name=(request.POST.get('name') or '').strip(),
            observed_date=observed_date,
            confirmed=True,
            source=(request.POST.get('source') or '').strip() or 'Administrator entry',
        )
        created = True
    else:
        previous = (
            f'{existing.name}|{existing.observed_date}|{existing.confirmed}|{existing.source}'
        )
        _invalidate_holiday_reviews(existing.date, existing.observed_date)
        existing.name = (request.POST.get('name') or '').strip()
        existing.observed_date = observed_date
        existing.confirmed = True
        existing.source = (
            (request.POST.get('source') or '').strip()
            or existing.source or 'Administrator entry'
        )
        existing.save(update_fields=['name', 'observed_date', 'confirmed', 'source'])
        holiday = existing
        created = False
        AuditLog.record(
            request.user, 'Trust business holiday updated', 'BusinessHoliday', holiday.pk,
            f'Previous: {previous}; new: {holiday.name}|{holiday.observed_date}|{holiday.confirmed}',
        )
    _invalidate_holiday_reviews(holiday_date, observed_date)
    if created:
        AuditLog.record(
            request.user, 'Trust business holiday added', 'BusinessHoliday', holiday.pk,
            f'{holiday.date} {holiday.name}'.strip(),
        )
    messages.success(request, 'Business holiday saved for deposit deadline calculations.')
    return redirect('trust_compliance_report')


@require_POST
def trust_migration_review_save(request):
    if not _is_admin(request):
        return redirect('admin_login')
    raw_date = (request.POST.get('cutover_date') or '').strip()
    cutover = parse_date(raw_date)
    if cutover is None:
        messages.error(request, 'Enter a valid cut-over date.')
        return redirect('trust_compliance_report')
    from decimal import Decimal, InvalidOperation
    from core.money import to_cents
    raw_qb = (request.POST.get('quickbooks_trust_balance') or '').strip()
    quickbooks = None
    if raw_qb:
        try:
            value = Decimal(raw_qb)
            if not value.is_finite():
                raise InvalidOperation
            quickbooks = to_cents(value)
        except (InvalidOperation, ValueError):
            messages.error(request, 'Enter a valid QuickBooks trust balance.')
            return redirect('trust_compliance_report')
    if request.POST.get('approve') == '1' and quickbooks is None:
        messages.error(
            request,
            'Enter an explicit QuickBooks trust balance before approving the migration.',
        )
        return redirect('trust_compliance_report')
    try:
        review = record_migration_review(
            cutover_date=cutover,
            quickbooks_trust_balance_cents=quickbooks,
            unresolved_issues=request.POST.get('unresolved_issues') or '',
            notes=request.POST.get('notes') or '',
            approve=request.POST.get('approve') == '1',
            actor=request.user,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'Historical migration review saved ({review.approved_status}).',
        )
    return redirect('trust_compliance_report')


@require_POST
def quickbooks_reconciliation_save(request):
    if not _is_admin(request):
        return redirect('admin_login')
    raw_month = (request.POST.get('month_end') or '').strip()
    month_date = parse_date(raw_month if len(raw_month) == 10 else f'{raw_month}-01')
    if month_date is None:
        messages.error(request, 'Choose a valid month for the reconciliation.')
        return redirect('trust_compliance_report')
    month_end = _month_end_for(month_date)
    from decimal import Decimal, InvalidOperation
    from core.money import to_cents
    raw_qb = (request.POST.get('trust_account_balance') or '').strip()
    trust_balance = None
    if raw_qb:
        try:
            value = Decimal(raw_qb)
            if not value.is_finite():
                raise InvalidOperation
            trust_balance = to_cents(value)
        except (InvalidOperation, ValueError):
            messages.error(request, 'Enter a valid QuickBooks trust balance.')
            return redirect('trust_compliance_report')
    if (
        request.POST.get('mark_reconciled') == '1'
        and trust_balance is None
    ):
        messages.error(
            request,
            'Enter the QuickBooks trust balance before marking the reconciliation complete.',
        )
        return redirect('trust_compliance_report')
    upload = request.FILES.get('uploaded_file')
    if upload is not None:
        suffix = FilePath(upload.name).suffix.lower()
        if suffix not in {'.pdf', '.jpg', '.jpeg', '.png'}:
            messages.error(request, 'Trust scans must be PDF, JPG or PNG files.')
            return redirect('trust_compliance_report')
        if upload.size > 10 * 1024 * 1024:
            messages.error(request, 'The reconciliation file must be 10 MB or smaller.')
            return redirect('trust_compliance_report')
    try:
        record = save_reconciliation_record(
            month_end=month_end,
            trust_account_balance_cents=trust_balance,
            notes=request.POST.get('notes') or '',
            upload=upload,
            actor=request.user,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
        return redirect('trust_compliance_report')
    actual_portal = record.trial_balance_cents
    difference = record.difference_for_portal(actual_portal)
    if trust_balance is None:
        messages.warning(
            request,
            'Reconciliation saved as incomplete because the QuickBooks trust balance is missing.',
        )
    elif difference != 0:
        messages.warning(
            request,
            f'Reconciliation discrepancy of {_plain_cents(abs(difference))}. '
            'Please review the trust ledger and QuickBooks records.',
        )
    elif not record.uploaded_file:
        messages.warning(
            request,
            'Reconciliation saved, but a supporting document is still required '
            'before this month can be locked.',
        )
    else:
        messages.success(
            request,
            'Reconciliation saved: the calculated portal trial balance matches '
            'the QuickBooks balance and supporting evidence is attached.',
        )
    return redirect('trust_compliance_report')


@require_POST
def trust_deadline_correction(request):
    """Authorized audited correction of a preserved historical deadline."""
    if not _is_admin(request):
        return redirect('admin_login')
    kind = (request.POST.get('kind') or '').strip()
    raw_id = (request.POST.get('target_id') or '').strip()
    corrected_raw = (request.POST.get('corrected_date') or '').strip()
    reason = (request.POST.get('reason') or '').strip()
    corrected_date = parse_date(corrected_raw)
    if not raw_id.isdigit() or corrected_date is None or not reason:
        messages.error(
            request,
            'Choose a deadline record, enter a valid corrected date and provide a reason.',
        )
        return redirect('trust_compliance_report')
    target = None
    if kind == 'deposit':
        target = TrustDeposit.objects.filter(pk=int(raw_id)).first()
    elif kind == 'balance':
        target = TrustBalancePayment.objects.filter(pk=int(raw_id)).first()
    elif kind == 'listing':
        target = TrustFileProfile.objects.filter(pk=int(raw_id)).first()
    if target is None:
        messages.error(request, 'That deadline record was not found.')
        return redirect('trust_compliance_report')
    try:
        correct_deadline(
            target, corrected_date=corrected_date, reason=reason, actor=request.user,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            'Historical deadline correction saved. The original deadline was preserved.',
        )
    return redirect('trust_compliance_report')

@require_GET
def trust_portal_balance_preview(request):
    """Admin-only JSON preview using the authoritative trust trial balance."""
    if not _is_admin(request):
        return JsonResponse({'error': 'Administrator access required.'}, status=403)
    raw = (request.GET.get('date') or '').strip()
    day = parse_date(raw)
    if day is None and raw:
        month_date = parse_date(raw if len(raw) == 10 else f'{raw}-01')
        if month_date is not None:
            day = _month_end_for(month_date)
    if day is None:
        return JsonResponse({'error': 'Enter a valid date.'}, status=400)
    cents = actual_portal_trust_balance_cents(day)
    return JsonResponse({
        'date': day.isoformat(),
        'portal_balance_cents': cents,
        'portal_balance': _plain_cents(cents),
    })


def quickbooks_reconciliation_download(request, pk):
    if not _is_admin(request):
        return redirect('admin_login')
    from transactions.models import QuickBooksReconciliation
    from django.shortcuts import get_object_or_404
    record = get_object_or_404(QuickBooksReconciliation, pk=pk)
    if not record.uploaded_file:
        messages.error(request, 'No reconciliation file is attached to that record.')
        return redirect('trust_compliance_report')
    response = FileResponse(
        record.uploaded_file.open('rb'),
        as_attachment=True,
        filename=record.uploaded_file.name.rsplit('/', 1)[-1],
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def quickbooks_reconciliation_history_download(request, pk):
    if not _is_admin(request):
        return redirect('admin_login')
    from django.shortcuts import get_object_or_404
    record = get_object_or_404(QuickBooksReconciliationHistory, pk=pk)
    if not record.uploaded_file:
        messages.error(request, 'No historical reconciliation file is attached to that record.')
        return redirect('trust_compliance_report')
    response = FileResponse(
        record.uploaded_file.open('rb'),
        as_attachment=True,
        filename=record.uploaded_file.name.rsplit('/', 1)[-1],
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def _parse_report_date(value, fallback):
    """Parse a YYYY-MM-DD filter, keeping the raw value for redisplay."""
    if not value:
        return fallback, ''
    try:
        return date.fromisoformat(value), ''
    except (TypeError, ValueError):
        return fallback, 'Enter dates as YYYY-MM-DD.'


def _volume_report_context(request) -> dict:
    today = timezone.localdate()
    start, start_error = _parse_report_date(
        request.GET.get('start'), date(today.year, 1, 1),
    )
    end, end_error = _parse_report_date(
        request.GET.get('end'), date(today.year, 12, 31),
    )
    date_error = start_error or end_error
    if not date_error and start > end:
        date_error = 'The start date must be on or before the end date.'

    agent_raw = (request.GET.get('agent') or '').strip()
    agent = None
    agent_error = ''
    if agent_raw:
        try:
            agent = AgentProfile.objects.select_related('user').get(pk=int(agent_raw))
        except (TypeError, ValueError, AgentProfile.DoesNotExist):
            agent_error = 'That agent could not be found.'

    report = None
    if agent is not None and not date_error:
        report = agent_volume_report(agent, start, end)

    return {
        'agents': AgentProfile.objects.select_related('user').order_by(
            'last_name', 'first_name', 'pk',
        ),
        'selected_agent': agent,
        'agent_id': agent_raw,
        'start': start,
        'end': end,
        'start_value': request.GET.get('start') or start.isoformat(),
        'end_value': request.GET.get('end') or end.isoformat(),
        'date_error': date_error,
        'agent_error': agent_error,
        'report': report,
        'generated_at': timezone.localtime(),
    }


class VolumeReportView(AdminRequiredMixin, TemplateView):
    """Administrator-only active/pending/closed volume report per agent."""

    template_name = 'reports/volume_report.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_volume_report_context(self.request))
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'reports/partials/volume_results.html', context)
        return super().render_to_response(context, **response_kwargs)


class VolumeReportPdfView(AdminRequiredMixin, View):
    """Server-generated PDF download with the same filters as the report."""

    def get(self, request):
        context = _volume_report_context(request)
        if context['report'] is None:
            reason = (
                context['date_error'] or context['agent_error']
                or 'Choose an agent to download the report.'
            )
            messages.error(request, reason)
            return redirect('volume_report')
        pdf = build_volume_report_pdf(context['report'])
        agent = context['selected_agent']
        slug = ''.join(
            character if character.isalnum() else '-'
            for character in agent.full_name.lower()
        ).strip('-') or 'agent'
        period = f'{context["start"].isoformat()}-to-{context["end"].isoformat()}'
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="volume-report-{slug}-{period}.pdf"'
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response
