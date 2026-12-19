"""Read-only production readiness check for the commission cap specification.

Run before activation and after importing historical opening mappings. Never
creates, edits or deletes financial records.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from agents.readiness import commission_cap_readiness_report
from core.money import format_cad_cents


class Command(BaseCommand):
    help = (
        'Read-only commission cap production readiness check: mode, posting gate, '
        'migrations, policies, plan periods, dates, legacy mapping, obligations and '
        'commission collection discrepancies. Never writes financial records.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--as-of', dest='as_of', help='YYYY-MM-DD evaluation date.')

    def handle(self, *args, **options):
        as_of = None
        if options.get('as_of'):
            try:
                as_of = date.fromisoformat(options['as_of'])
            except ValueError as exc:
                raise CommandError('Enter --as-of as YYYY-MM-DD.') from exc
        report = commission_cap_readiness_report(as_of=as_of)
        self.stdout.write('Commission cap readiness check (READ-ONLY)')
        self.stdout.write(f'Evaluation date: {report["as_of"]}')
        self.stdout.write(f'Current commission cap mode: {report["current_mode"]}')
        self.stdout.write(
            'Specification engine active: '
            + ('yes' if report['spec_active'] else 'no')
        )
        self.stdout.write(
            'Financial posting enabled: '
            + ('yes' if report['posting_enabled'] else 'no')
            + ' · policies configured: '
            + ('yes' if report['policies_configured'] else 'no')
            + ' · posting gate available: '
            + ('yes' if report['finalisation_available'] else 'no')
        )
        if report['missing_policy_fields']:
            self.stdout.write(
                'Missing financial configuration fields: '
                + ', '.join(report['missing_policy_fields'])
            )
        self.stdout.write(
            'Database migrations: '
            + (
                f'{len(report["pending_migrations"])} pending — '
                + ', '.join(report['pending_migrations'])
                if report['pending_migrations'] else 'up to date'
            )
        )
        self.stdout.write(
            f'Agents total: {report["agents_total"]} · active: '
            f'{report["active_agents_count"]} · agents with configured cap periods: '
            f'{report["agents_with_periods_count"]} · active agents missing applicable '
            f'period: {len(report["agents_missing_periods"])}'
        )
        for agent in report['agents_missing_periods']:
            self.stdout.write(f'  Missing period: {agent["name"]} (#{agent["id"]})')
        self.stdout.write(
            f'Overlapping plan period pairs: {report["overlapping_period_count"]} · '
            f'invalid period terms: {report["invalid_period_count"]} · missing '
            f'qualifying dates: {report["missing_qualifying_date_count"]}'
        )
        for example in report['missing_qualifying_date_examples']:
            self.stdout.write(f'  Missing date: {example}')
        self.stdout.write(
            'Legacy history (preserved unchanged): '
            f'CapContribution {report["legacy_contributions_count"]} '
            f'(unmapped {report["unmapped_legacy_contributions"]}, '
            f'{format_cad_cents(report["legacy_contribution_cents"])}) · '
            f'FileCapPosting {report["legacy_file_postings_count"]} '
            f'(unmapped {report["unmapped_legacy_postings"]}) · '
            f'AgentPayout {report["legacy_payouts_count"]} '
            f'(missing recognized settlement history {report["unreconciled_paid_files_count"]}) · '
            f'opening mappings {report["imported_opening_mappings_count"]} · '
            f'audited legacy reconciliations {report["legacy_reconciliations_count"]} '
            f'(non-financial {report["nonfinancial_legacy_reconciliations_count"]}, '
            f'cancelled {report["cancelled_legacy_reconciliations_count"]})'
        )
        self.stdout.write(
            f'Outstanding cap invoices: {report["outstanding_invoice_count"]} '
            f'({format_cad_cents(report["outstanding_invoice_cents"])} remaining) · '
            f'outstanding credits: {report["outstanding_credit_count"]} '
            f'({format_cad_cents(report["outstanding_credit_cents"])} remaining)'
        )
        self.stdout.write(
            f'Historical opening-mapping target discrepancies: '
            f'{report["mapping_discrepancy_count"]}'
        )
        self.stdout.write(
            f'Commission basis discrepancies on active files: '
            f'{report["commission_basis_discrepancy_count"]} · collection differences '
            f'reviewed: {report["collection_mismatch_count"]}'
        )
        self.stdout.write(
            'Commission collection policy: '
            + ('ON' if report['collection_policy_enabled'] else 'OFF')
            + f' · due days: {report["collection_due_days"]}'
        )
        if report['warnings']:
            self.stdout.write('')
            self.stdout.write('Warnings / notes:')
            for warning in report['warnings']:
                self.stdout.write(f'  - {warning}')
        if report['blockers']:
            self.stdout.write('')
            self.stdout.write('Actionable blockers:')
            for index, blocker in enumerate(report['blockers'], start=1):
                self.stdout.write(f'  {index}. {blocker}')
        self.stdout.write('')
        if report['ready']:
            self.stdout.write(self.style.SUCCESS('READY FOR ACTIVATION'))
        else:
            self.stdout.write(self.style.ERROR('NOT READY FOR ACTIVATION'))
        self.stdout.write(
            'Read-only pass: no database records were created, changed or deleted. '
            'Activation still requires explicit --enable --confirm authorization and '
            'is never performed by this check.'
        )
