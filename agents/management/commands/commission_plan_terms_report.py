"""Read-only report of active agents' current and historical plan terms.

Lists profile terms, effective-dated CommissionPlanHistory rows and confirmed
CapPlanPeriod rows with applicable dates, highlighting missing current cap
coverage and date/term gaps for activation review. Never writes data.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from agents.cap_engine import CapPlanPeriod, strict_plan_for_date
from agents.models import AgentProfile, CommissionPlanHistory
from core.money import format_cad_cents


class Command(BaseCommand):
    help = (
        'Read-only report of active agents\' current profile plan terms, '
        'CommissionPlanHistory effective dates and CapPlanPeriod coverage. '
        'Never creates, edits or deletes records.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--agent', help='Optional AgentProfile primary key.')
        parser.add_argument('--as-of', dest='as_of', help='YYYY-MM-DD applicability date.')
        parser.add_argument('--all', action='store_true', help='Include On Hold and Moved agents too.')

    def handle(self, *args, **options):
        as_of = timezone.localdate()
        if options.get('as_of'):
            try:
                as_of = date.fromisoformat(options['as_of'])
            except ValueError as exc:
                raise CommandError('Enter --as-of as YYYY-MM-DD.') from exc
        agents = AgentProfile.objects.all().order_by('pk')
        if options.get('agent'):
            if not str(options['agent']).isdigit():
                raise CommandError('Pass --agent as the numeric AgentProfile primary key.')
            agents = agents.filter(pk=int(options['agent']))
        elif not options.get('all'):
            agents = agents.filter(status='active')
        self.stdout.write(
            'Commission plan terms report (READ-ONLY) — '
            f'as of {as_of.isoformat()} · '
            f'{"all agents" if options.get("all") or options.get("agent") else "active agents only"}'
        )
        self.stdout.write(
            'Profile terms and CommissionPlanHistory are legacy/current settings; '
            'CapPlanPeriod rows are the only authoritative spec-mode effective-dated '
            'cap periods. Missing CapPlanPeriod coverage requires explicit confirmation.'
        )
        count = 0
        for agent in agents:
            count += 1
            self.stdout.write('')
            self.stdout.write(
                f'=== {agent.full_name} (#{agent.pk}) · status {agent.get_status_display()} · '
                f'joined {agent.date_joined_cb or "not recorded"} ==='
            )
            profile_terms = (
                f'plan={agent.get_plan_display()} · '
                + (
                    f'fixed_fee={format_cad_cents(agent.fixed_fee_cents)}'
                    if agent.plan == 'fixed' else
                    f'split={agent.split_percentage}%'
                )
                + f' · annual_cap={format_cad_cents(agent.annual_cap_cents)} · '
                f'fee_after_cap={format_cad_cents(agent.fee_after_cap_cents)} · '
                f'legacy_cap_accumulated={format_cad_cents(agent.cap_accumulated_cents)} '
                '(legacy field, not spec ledger usage)'
            )
            self.stdout.write(f'Current profile terms: {profile_terms}')
            current_period = strict_plan_for_date(agent, as_of)
            if current_period is not None:
                self.stdout.write(
                    f'Applicable CapPlanPeriod on {as_of}: #{current_period.pk} '
                    f'{current_period.effective_from} – '
                    f'{current_period.effective_to or date(current_period.effective_from.year, 12, 31)} · '
                    f'{current_period.get_plan_display()} · '
                    + (
                        f'fixed_fee={format_cad_cents(current_period.fixed_fee_cents)}'
                        if current_period.plan == 'fixed' else
                        f'split={current_period.split_percentage}%'
                    )
                    + f' · cap={format_cad_cents(current_period.annual_cap_cents)} · '
                    f'fee_after_cap={format_cad_cents(current_period.fee_after_cap_cents)} · '
                    f'GST={current_period.gst_rate}'
                )
            else:
                self.stdout.write(
                    f'Applicable CapPlanPeriod on {as_of}: MISSING — no confirmed '
                    'effective-dated plan period covers this date.'
                )
            history = list(CommissionPlanHistory.objects.filter(agent=agent).order_by(
                'effective_from', 'pk',
            ))
            if history:
                self.stdout.write('CommissionPlanHistory (legacy/profile history):')
                for item in history:
                    terms = (
                        f'fixed_fee={format_cad_cents(item.fixed_fee_cents)}'
                        if item.plan == 'fixed' else
                        f'split={item.split_percentage}%'
                    )
                    self.stdout.write(
                        f'  effective {item.effective_from} · {item.get_plan_display()} · '
                        f'{terms} · annual_cap={format_cad_cents(item.annual_cap_cents)} · '
                        f'fee_after_cap={format_cad_cents(item.fee_after_cap_cents)} · '
                        f'created {item.created_at.date()}'
                    )
            else:
                self.stdout.write('CommissionPlanHistory: none recorded.')
            periods = list(CapPlanPeriod.objects.filter(agent=agent).order_by(
                'effective_from', 'pk',
            ))
            if periods:
                self.stdout.write('CapPlanPeriod rows (authoritative spec-mode coverage):')
                for period in periods:
                    end = period.effective_to or date(period.effective_from.year, 12, 31)
                    if end < as_of:
                        status = 'prior'
                    elif period.effective_from > as_of:
                        status = 'scheduled'
                    else:
                        status = 'current'
                    terms = (
                        f'fixed_fee={format_cad_cents(period.fixed_fee_cents)}'
                        if period.plan == 'fixed' else
                        f'split={period.split_percentage}%'
                    )
                    self.stdout.write(
                        f'  #{period.pk} [{status}] {period.effective_from} – {end} · '
                        f'{period.get_plan_display()} · {terms} · '
                        f'annual_cap={format_cad_cents(period.annual_cap_cents)} · '
                        f'fee_after_cap={format_cad_cents(period.fee_after_cap_cents)} · '
                        f'GST={period.gst_rate} · source_key={period.source_key or "—"}'
                    )
            else:
                self.stdout.write(
                    'CapPlanPeriod rows: NONE — current profile/history terms have not '
                    'been confirmed as an effective-dated spec cap period.'
                )
        self.stdout.write('')
        self.stdout.write(f'Agents reported: {count}')
        self.stdout.write('No database records were created, changed or deleted.')
