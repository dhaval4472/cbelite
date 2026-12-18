from datetime import date

from django.contrib import messages
from django.contrib.auth import logout
from django.db.models import Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from pathlib import Path as FilePath
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.generic import TemplateView, View

from agents.models import AgentProfile
from agents.reminders import month_event_counts, month_events
from contacts.models import Contact
from core.mixins import AdminRequiredMixin
from core.models import AuditLog, BusinessConfig
from core.money import from_cents
from transactions.models import TransactionFile
from transactions.trust_exports import (
    build_csv_bytes, build_pdf_bytes, build_xlsx_bytes, csv_response,
    pdf_response, xlsx_response,
)
from transactions.services import (
    agent_volume_report, parse_as_of, shift_month, trust_account_report,
    trust_ledger_trial_balance,
)
from transactions.volume_pdf import build_volume_report_pdf
from transactions.trust_workflow import (
    disbursements_journal, fiscal_year_bounds, late_deposits, lock_period,
    outstanding_items, receipts_journal, record_migration_review,
    stale_balances, unlock_period, year_end_package,
)
from transactions.models import (
    BusinessHoliday, QuickBooksReconciliation, TrustMigrationReview,
    TrustPeriodLock,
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
    ).exclude(status='void').order_by('file_number')[:8]
    return JsonResponse({'results': [{
        'pk': file.pk,
        'file_number': file.file_number,
        'address': file.address,
        'status': file.get_status_display(),
        'url': reverse('file_detail', kwargs={'pk': file.pk}),
    } for file in files]})


def address_suggestions(request):
    """Admin-only address suggestions sourced from saved files and contacts."""
    if not _is_admin(request):
        return JsonResponse({'results': []}, status=403)
    q = (request.GET.get('q') or '').strip()
    if len(q) < 3:
        return JsonResponse({'results': []})

    file_rows = TransactionFile.objects.filter(
        Q(address__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(status='void').exclude(address='').values('address', 'city', 'postal_code')[:10]
    contact_rows = Contact.objects.filter(
        Q(address__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(address='').values(
        'address', 'city', 'province', 'postal_code', 'country'
    )[:10]

    rows = [dict(row) for row in list(file_rows) + list(contact_rows)]
    rows.sort(key=lambda row: bool(row.get('postal_code')), reverse=True)

    seen = set()
    results = []
    for row in rows:
        address = (row.get('address') or '').strip()
        city = (row.get('city') or '').strip()
        postal_code = (row.get('postal_code') or '').strip()
        key = (' '.join(address.split()).casefold(), city.casefold(), postal_code.casefold())
        if not address or key in seen:
            continue
        seen.add(key)
        results.append({
            'address': address,
            'city': city,
            'province': (row.get('province') or '').strip(),
            'postal_code': postal_code,
            'country': (row.get('country') or '').strip(),
        })
        if len(results) >= 10:
            break
    return JsonResponse({'results': results})


class OverviewView(AdminRequiredMixin, TemplateView):
    template_name = 'core/overview.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        files = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        ).filter(review_status='approved').exclude(status='void')
        status_labels = [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        counts = {choice: files.filter(status=choice).count()
                  for choice, _ in status_labels}
        context['status_counts'] = counts
        context['status_labels'] = status_labels
        context['total_files'] = files.count()
        context['today'] = timezone.localdate()
        context['recent_files'] = files.order_by('-created_at', '-pk')[:8]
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
        'receipts', 'disbursements', 'outstanding', 'late_deposits',
        'stale_balances', 'trial_balance', 'year_end', 'year_end_zip',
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
        for entry in group.get('rows', []):
            source = entry.get('entry')
            reference = getattr(source, 'reference', '') if source is not None else ''
            payer_payee = ''
            if source is not None:
                payer_payee = (
                    getattr(source, 'payer', '') or getattr(source, 'received_from', '')
                    or getattr(source, 'paid_to', '') or ''
                )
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
        date_from = parse_date(date_from_raw) if date_from_raw else None
        date_to = parse_date(date_to_raw) if date_to_raw else None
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
        clear_params = f'q={search}' if search else ''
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
            'date_clear_query': clear_params,
        }
        context.update(trust_account_report(
            search, date_from=date_from, date_to=date_to,
        ))
        return context

    def get(self, request, *args, **kwargs):
        export_format = _report_export_format(request)
        if export_format:
            context = self._context()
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
            return render(self.request, 'reports/partials/trust_results.html', context)
        return super().render_to_response(context, **response_kwargs)


def _truthy(value) -> bool:
    return str(value or '').strip().lower() in {'1', 'true', 'on', 'yes'}


def _trial_balance_query(as_of, search, include_zero, only_negative) -> str:
    from urllib.parse import urlencode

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
        'receipts': receipts_journal(date_from, date_to),
        'disbursements': disbursements_journal(date_from, date_to),
        'outstanding': outstanding_items(as_of=as_of_date),
        'late_deposits': late_deposits(date_from, date_to, as_of=as_of_date),
        'stale_balances': stale_balances(days=stale_days, as_of=as_of_date),
        'year_end': year_end_package(year_end_date),
        'period_locks': TrustPeriodLock.objects.select_related('locked_by', 'unlocked_by')[:24],
        'holidays': BusinessHoliday.objects.all()[:60],
        'reconciliations': QuickBooksReconciliation.objects.select_related('uploaded_by')[:24],
        'migration_reviews': TrustMigrationReview.objects.select_related(
            'approved_by', 'created_by',
        )[:12],
        'reconciliation_years': range(today.year + 1, today.year - 6, -1),
        'today': today,
    }


def _receipts_export_table(context):
    headers = [
        'Date deposited', 'Receipt number', 'File number', 'Property address',
        'Payer', 'Method', 'Reference', 'Amount', 'Reversal information',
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
            reversal,
        ])
    return headers, rows


def _disbursements_export_table(context):
    headers = [
        'Date issued', 'Cheque / reference number', 'File number',
        'Property address', 'Payee', 'Purpose', 'Method', 'Amount',
        'Clearance status', 'Gap note',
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
        'outstanding': package.get('outstanding') or {},
    }
    trial_headers = [
        'Month end', 'File number', 'Property address', 'Agent',
        'Debit balance', 'Credit balance', 'Net balance',
    ]
    trial_rows = []
    for item in package['trial_balances']:
        month_end = item['month_end']
        report = item['trial_balance']
        month_rows = []
        for row in report.get('rows', []):
            month_rows.append([
                month_end.isoformat(), row.get('trade_number', ''),
                row.get('address', ''), row.get('agent', ''),
                _money_export(row.get('debit_cents')),
                _money_export(row.get('credit_cents')),
                _money_export(row.get('balance_cents')),
            ])
        month_rows.append([
            month_end.isoformat(), 'BROKERAGE TOTAL', '', '', '', '',
            _money_export(report.get('displayed_total_cents')),
        ])
        trial_rows.extend(month_rows)
    receipts_headers, receipts_rows = _receipts_export_table(package_context)
    disb_headers, disb_rows = _disbursements_export_table(package_context)
    outstanding_headers, outstanding_rows = _outstanding_export_table(package_context)
    ledger_rows = []
    for ledger in package.get('file_ledgers', []):
        for row in ledger['rows']:
            source = row.get('entry')
            ledger_rows.append([
                ledger['file_number'],
                row['date'].isoformat() if row.get('date') else '',
                getattr(source, 'reference', '') if source is not None else '',
                row.get('particulars', ''),
                _money_export(row.get('credit_cents')) if row.get('credit_cents') else '',
                _money_export(row.get('debit_cents')) if row.get('debit_cents') else '',
                _money_export(row.get('balance_cents')),
            ])
    ledger_headers = [
        'File number', 'Transaction date', 'Reference', 'Description',
        'Money in / CR', 'Money out / DR', 'Running balance',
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
            month_rows = []
            for row in report.get('rows', []):
                month_rows.append([
                    row.get('trade_number', ''), row.get('address', ''),
                    row.get('agent', ''),
                    _money_export(row.get('debit_cents')),
                    _money_export(row.get('credit_cents')),
                    _money_export(row.get('balance_cents')),
                ])
            month_headers = [
                'File number', 'Property address', 'Agent',
                'Debit balance', 'Credit balance', 'Net balance',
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
        for recon in package.get('reconciliations', []):
            summary_rows.append([
                recon.month_end.isoformat(),
                _money_export(recon.trial_balance_cents),
                _money_export(recon.trust_account_balance_cents),
                _money_export(recon.difference_cents),
                'Reconciled' if recon.difference_cents == 0 else 'Discrepancy — not reconciled',
            ])
        archive.writestr(
            f'{prefix}/reconciliation-summary.csv',
            build_csv_bytes(
                ['Month end', 'Portal trial balance', 'QuickBooks balance',
                 'Difference', 'Status'],
                summary_rows,
            ),
        )
        migration_rows = [
            [
                review.cutover_date.isoformat(),
                _money_export(review.portal_trust_balance_cents),
                _money_export(review.quickbooks_trust_balance_cents),
                _money_export(review.difference_cents),
                review.unresolved_issues,
                review.approved_status,
            ]
            for review in package.get('migration_reviews', [])
        ]
        archive.writestr(
            f'{prefix}/migration-review-summary.csv',
            build_csv_bytes(
                ['Cut-over date', 'Portal trust balance', 'QuickBooks trust balance',
                 'Difference', 'Unresolved issues', 'Approval status'],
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


@require_POST
def trust_holiday_update(request):
    if not _is_admin(request):
        return redirect('admin_login')
    action = (request.POST.get('action') or 'add').strip()
    if action == 'delete':
        holiday = BusinessHoliday.objects.filter(pk=request.POST.get('holiday') or 0).first()
        if holiday is not None:
            label = f'{holiday.date} {holiday.name}'.strip()
            holiday.delete()
            AuditLog.record(
                request.user, 'Trust business holiday removed', 'BusinessHoliday', '',
                f'Removed holiday {label}.',
            )
            messages.success(request, 'Business holiday removed.')
        else:
            messages.error(request, 'That holiday record was not found.')
        return redirect('trust_compliance_report')
    raw = (request.POST.get('date') or '').strip()
    holiday_date = parse_date(raw)
    if holiday_date is None:
        messages.error(request, 'Enter a valid holiday date.')
        return redirect('trust_compliance_report')
    holiday, created = BusinessHoliday.objects.update_or_create(
        date=holiday_date,
        defaults={'name': (request.POST.get('name') or '').strip()},
    )
    AuditLog.record(
        request.user,
        'Trust business holiday added' if created else 'Trust business holiday updated',
        'BusinessHoliday', holiday.pk, f'{holiday.date} {holiday.name}'.strip(),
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
    try:
        portal = to_cents(Decimal(
            (request.POST.get('portal_trust_balance') or '0').strip() or '0'
        ))
        quickbooks = to_cents(Decimal(
            (request.POST.get('quickbooks_trust_balance') or '0').strip() or '0'
        ))
    except (InvalidOperation, ValueError):
        messages.error(request, 'Enter valid cut-over trust balances.')
        return redirect('trust_compliance_report')
    try:
        review = record_migration_review(
            cutover_date=cutover,
            portal_trust_balance_cents=portal,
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
    month_end = parse_date(raw_month if len(raw_month) == 10 else f'{raw_month}-01')
    if month_end is None:
        messages.error(request, 'Choose a valid month for the reconciliation.')
        return redirect('trust_compliance_report')
    month_end = date(month_end.year, month_end.month, 1)
    from calendar import monthrange
    from decimal import Decimal, InvalidOperation
    from core.money import to_cents
    month_end = date(month_end.year, month_end.month, monthrange(month_end.year, month_end.month)[1])
    trust_balance = None
    trial_balance = None
    try:
        if (request.POST.get('trust_account_balance') or '').strip():
            trust_balance = to_cents(Decimal(request.POST['trust_account_balance'].strip()))
        if (request.POST.get('trial_balance') or '').strip():
            trial_balance = to_cents(Decimal(request.POST['trial_balance'].strip()))
    except (InvalidOperation, ValueError):
        messages.error(request, 'Enter valid reconciliation amounts.')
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
    from transactions.models import QuickBooksReconciliationHistory
    existing = QuickBooksReconciliation.objects.filter(month_end=month_end).first()
    previous_summary = ''
    if existing is not None:
        previous_summary = (
            f' Previous: QuickBooks {existing.trust_account_balance_cents}, '
            f'portal {existing.trial_balance_cents}, file '
            f'{existing.uploaded_file.name.rsplit("/", 1)[-1] if existing.uploaded_file else "none"}.'
        )
        QuickBooksReconciliationHistory.objects.create(
            month_end=existing.month_end,
            trust_account_balance_cents=existing.trust_account_balance_cents,
            trial_balance_cents=existing.trial_balance_cents,
            uploaded_file=existing.uploaded_file.name if existing.uploaded_file else '',
            notes=existing.notes,
            uploaded_by=existing.uploaded_by,
            replaced_by=request.user,
            original_record_id=existing.pk,
        )
    record, created = QuickBooksReconciliation.objects.update_or_create(
        month_end=month_end,
        defaults={
            'trust_account_balance_cents': trust_balance,
            'trial_balance_cents': trial_balance,
            'notes': (request.POST.get('notes') or '').strip(),
            'uploaded_by': request.user,
        },
    )
    if upload is not None:
        record.uploaded_file = upload
        record.save(update_fields=['uploaded_file'])
    discrepancy = record.difference_cents
    AuditLog.record(
        request.user,
        'QuickBooks reconciliation uploaded' if created else 'QuickBooks reconciliation replaced',
        'QuickBooksReconciliation',
        record.pk,
        f'{month_end:%B %Y} reconciliation record saved; no automatic bank reconciliation '
        f'was performed. Difference: {discrepancy} cents.{previous_summary}',
    )
    if discrepancy not in (None, 0):
        messages.warning(
            request,
            f'QuickBooks reconciliation saved with a discrepancy of '
            f'${abs(from_cents(discrepancy)):,.2f}. The period is not reconciled '
            'until the difference is resolved.',
        )
    else:
        messages.success(
            request,
            'QuickBooks reconciliation record saved. The portal did not connect to '
            'or reconcile the bank account automatically.',
        )
    return redirect('trust_compliance_report')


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
