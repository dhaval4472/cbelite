"""Explicit audited opening plan-period import with a stable source key.

Repeat runs with the same --source-key return the existing period without
creating a duplicate. Nothing is imported unless --confirm is supplied.
"""
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from agents.cap_engine import CapPlanPeriod, create_plan_period
from agents.models import AgentProfile
from core.money import to_cents
from core.models import AuditLog


class Command(BaseCommand):
    help = (
        'Explicit audited import of one opening/closing-reconciliation CapPlanPeriod '
        'using a stable --source-key. Requires --confirm and never rewrites prior periods.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--agent', required=True, help='AgentProfile primary key.')
        parser.add_argument('--effective-from', required=True, help='YYYY-MM-DD period start.')
        parser.add_argument('--effective-to', help='YYYY-MM-DD period end (default Dec 31 of start year).')
        parser.add_argument('--plan', required=True, choices=['fixed', 'split'])
        parser.add_argument('--split-percentage', help='Percentage for Split plan, e.g. 13.5.')
        parser.add_argument('--fixed-fee', help='Fixed fee in dollars, e.g. 399.00.')
        parser.add_argument('--annual-cap', required=True, help='Annual cap in dollars, e.g. 10000.00.')
        parser.add_argument('--fee-after-cap', required=True, help='Crossing minimum/post-cap fee in dollars, e.g. 250.00.')
        parser.add_argument('--gst-rate', default='0.05', help='GST fraction, e.g. 0.05 for 5%%.')
        parser.add_argument('--requested-on', help='Optional request date YYYY-MM-DD.')
        parser.add_argument('--reason', default='', help='Audited opening reconciliation reason.')
        parser.add_argument('--source-key', required=True, help='Stable source/import identity for idempotent reruns.')
        parser.add_argument('--confirm', action='store_true', help='Required explicit confirmation.')

    def handle(self, *args, **options):
        if not options['confirm']:
            raise CommandError(
                'Refusing to import a plan period without --confirm. Review source '
                'evidence and the read-only reconciliation first.'
            )
        source_key = (options['source_key'] or '').strip()
        if not source_key:
            raise CommandError('--source-key is required.')
        try:
            agent = AgentProfile.objects.get(pk=int(options['agent']))
        except (AgentProfile.DoesNotExist, TypeError, ValueError) as exc:
            raise CommandError('AgentProfile not found.') from exc
        try:
            effective_from = date.fromisoformat(options['effective_from'])
            effective_to = (
                date.fromisoformat(options['effective_to'])
                if options.get('effective_to') else None
            )
            requested_on = (
                date.fromisoformat(options['requested_on'])
                if options.get('requested_on') else None
            )
        except ValueError as exc:
            raise CommandError('Enter dates as YYYY-MM-DD.') from exc
        existing = CapPlanPeriod.objects.filter(source_key=source_key).first()
        if existing is not None:
            self.stdout.write(
                f'Already imported (source {source_key}): period #{existing.pk} '
                f'{existing.effective_from} – {existing.effective_to} for '
                f'{existing.agent.full_name}. No duplicate created.'
            )
            return
        if CapPlanPeriod.objects.filter(
            agent=agent, effective_from=effective_from,
        ).exists() or CapPlanPeriod.objects.filter(source_key=source_key).exists():
            raise CommandError(
                'A period already exists for that agent/effective date or source key; '
                'do not overwrite historical plan terms. Review manually.'
            )
        try:
            split_percentage = (
                Decimal(options['split_percentage'])
                if options.get('split_percentage') else None
            )
            fixed_fee_cents = to_cents(options.get('fixed_fee') or '0')
            annual_cap_cents = to_cents(options['annual_cap'])
            fee_after_cap_cents = to_cents(options['fee_after_cap'])
            gst_rate = Decimal(options.get('gst_rate') or '0.05')
        except (ValueError, ArithmeticError) as exc:
            raise CommandError('Enter valid numeric amounts/percentages.') from exc
        try:
            with transaction.atomic():
                period = create_plan_period(
                    agent,
                    plan=options['plan'],
                    effective_from=effective_from,
                    split_percentage=split_percentage,
                    fixed_fee_cents=fixed_fee_cents,
                    annual_cap_cents=annual_cap_cents,
                    fee_after_cap_cents=fee_after_cap_cents,
                    gst_rate=gst_rate,
                    effective_to=effective_to,
                    requested_on=requested_on,
                    change_reason=(
                        f'Opening reconciliation import [{source_key}]: '
                        f'{options.get("reason") or "no reason supplied"}'
                    ),
                    source_key=source_key,
                    actor=None,
                )
                AuditLog.record(
                    None, 'Cap opening plan imported', 'CapPlanPeriod', period.pk,
                    f'{agent.full_name}: source {source_key}; period '
                    f'{period.effective_from} – {period.effective_to}; '
                    f'{period.get_plan_display()}; cap '
                    f'{annual_cap_cents} cents; reason: '
                    f'{options.get("reason") or "not provided"}.',
                )
        except (ValueError, ValidationError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(
            f'Imported opening plan period #{period.pk} for {agent.full_name} '
            f'({period.effective_from} – {period.effective_to}) with stable source '
            f'{source_key}. Repeat runs are idempotent.'
        ))
