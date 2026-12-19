"""Read-only cap invoice/credit due list; optional idempotent day-30 flagging."""
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from agents.cap_engine import cap_collection_due_list
from core.money import format_cad_cents


class Command(BaseCommand):
    help = (
        'List outstanding commission-cap invoices/credits with day-30 due status. '
        'Default is read-only; --flag marks unpaid items at/after the due day '
        'idempotently (one audit/flag per item, never a payment).'
    )

    def add_arguments(self, parser):
        parser.add_argument('--as-of', dest='as_of', help='YYYY-MM-DD evaluation date.')
        parser.add_argument(
            '--flag', action='store_true',
            help='Idempotently flag outstanding items at/after the due date for invoicing.',
        )

    def handle(self, *args, **options):
        as_of = None
        if options.get('as_of'):
            try:
                as_of = date.fromisoformat(options['as_of'])
            except ValueError as exc:
                raise CommandError('Enter --as-of as YYYY-MM-DD.') from exc
        report = cap_collection_due_list(
            as_of=as_of, flag_overdue=bool(options.get('flag')),
        )
        self.stdout.write(
            f'Commission cap collection due list — as of {report["as_of"]} '
            f'({report["due_days"]} calendar-day due policy; '
            f'auto-collection policy {"ON" if report["policy_enabled"] else "OFF"})'
        )
        self.stdout.write(
            f'Open: {report["open_count"]} · Overdue: {report["overdue_count"]} · '
            f'Outstanding: {format_cad_cents(report["outstanding_total_cents"])} · '
            f'Overdue outstanding: {format_cad_cents(report["overdue_total_cents"])}'
        )
        if not report['rows']:
            self.stdout.write('No open cap invoices or credits.')
        for row in report['rows']:
            obligation = row['obligation']
            self.stdout.write(
                f'  {row["status_label"]} · {row["agent"].full_name} '
                f'({row["agent_status"]}) · file {row["origin_file"].file_number} · '
                f'{row["direction"]} · cap period '
                f'{row["cap_period_start"]}–{row["cap_period_end"]} · '
                f'remaining {format_cad_cents(row["remaining_cents"])} '
                f'(pre-GST {format_cad_cents(row["remaining_principal_cents"])} + '
                f'GST {format_cad_cents(row["remaining_gst_cents"])}) · '
                f'origin {row["origin_date"]} · due {row["due_date"]}'
                f'{" · days overdue " + str(row["days_overdue"]) if row["days_overdue"] else ""}'
                f'{" · flagged " + str(row["overdue_flagged_on"]) if row["overdue_flagged_on"] else ""}'
                f' · ref {row["reference"] or "—"}'
            )
        if options.get('flag'):
            self.stdout.write(
                f'Flagging pass complete: {report["newly_flagged_count"]} newly flagged. '
                'A flag/reminder is not a payment; remaining balances are unchanged.'
            )
        else:
            self.stdout.write('Read-only pass: no records changed. Use --flag to run the idempotent reminder flag.')
        self.stdout.write('No payment, invoice email, bank action or financial posting was executed.')
