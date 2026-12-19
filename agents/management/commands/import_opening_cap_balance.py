"""Explicit audited reconciliation of legacy cap records.

Financial ``opening_balance`` mappings append one immutable imported
CapLedgerEntry linked to one audited LegacyCapReconciliation row (recognizing
paired CapContribution and FileCapPosting records as one economic event).
Non-financial dispositions (forecast, uncollected_charge, duplicate_reference,
zero_value, cancelled_transaction) create only an immutable audited mapping
with no ledger, obligation, payout, Trust entry, credit or refund.

Defaults to a read-only dry run. Requires --confirm to write. Existing legacy
rows are never modified. Repeat runs with the same stable --source-key are
idempotent.
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from agents.cap_engine import (
    CapPlanPeriod, import_opening_cap_balance, reconcile_legacy_cap_records,
)
from agents.models import AgentProfile, LegacyCapReconciliation
from accounts.models import User
from core.money import to_cents
from transactions.models import TransactionFile


class Command(BaseCommand):
    help = (
        'Explicit audited historical legacy-cap reconciliation mapping with '
        'dry-run, paired CapContribution/FileCapPosting recognition, non-financial '
        'dispositions, source transaction/date, signed pre-GST/GST for financial '
        'opening balances, stable source identity and duplicate prevention.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--agent', required=True, help='AgentProfile primary key.')
        parser.add_argument('--source-key', required=True, help='Stable source identity; repeat runs return the existing mapping.')
        parser.add_argument(
            '--disposition', default='opening_balance',
            choices=[choice for choice, _label in LegacyCapReconciliation.DISPOSITION_CHOICES],
            help='opening_balance (financial ledger import) or non-financial disposition.',
        )
        parser.add_argument('--amount', help='Signed pre-GST amount in dollars; required for opening_balance, forbidden non-zero otherwise.')
        parser.add_argument('--gst', help='Separately identified signed GST in dollars; required for opening_balance, forbidden non-zero otherwise.')
        parser.add_argument('--year', help='Calendar year cross-check for the mapped cap period.')
        parser.add_argument('--plan-period', help='Explicit CapPlanPeriod primary key covering the source date.')
        parser.add_argument('--source-date', help='YYYY-MM-DD source transaction qualifying date.')
        parser.add_argument('--transaction-file', help='Source TransactionFile id or file number.')
        parser.add_argument('--source-reference', default='', help='Reference text when no portal transaction exists.')
        parser.add_argument('--legacy-contribution', help='Legacy CapContribution primary key to recognize.')
        parser.add_argument('--legacy-posting', help='Legacy FileCapPosting primary key to recognize with the same event.')
        parser.add_argument('--legacy-payout', help='Legacy AgentPayout primary key to recognize.')
        parser.add_argument('--evidence-reference', default='', help='Evidence/document reference supporting the reconciliation disposition.')
        parser.add_argument('--reason', required=True, help='Required reconciliation reason.')
        parser.add_argument('--operator', required=True, help='Required operator name/details for the audit trail.')
        parser.add_argument('--actor', help='Optional administrator user id/username/email for AuditLog attribution.')
        parser.add_argument('--dry-run', action='store_true', help='Show the proposed mapping without writing (default).')
        parser.add_argument('--confirm', action='store_true', help='Write the immutable reconciliation mapping/entry.')

    def handle(self, *args, **options):
        if options['dry_run'] and options['confirm']:
            raise CommandError('Choose either --dry-run or --confirm, not both.')
        dry_run = not options['confirm']
        disposition = options.get('disposition') or 'opening_balance'
        if disposition == 'opening_balance':
            if options.get('amount') is None or options.get('gst') is None:
                raise CommandError('opening_balance requires both --amount (signed pre-GST) and --gst.')
        else:
            if options.get('amount') not in (None, '') or options.get('gst') not in (None, ''):
                if options.get('amount') not in (None, '', '0', '0.00') or options.get('gst') not in (None, '', '0', '0.00'):
                    raise CommandError('Non-financial dispositions cannot carry a pre-GST amount or GST.')
        try:
            agent = AgentProfile.objects.get(pk=int(options['agent']))
        except (AgentProfile.DoesNotExist, TypeError, ValueError) as exc:
            raise CommandError('AgentProfile not found.') from exc
        try:
            amount_cents = (
                to_cents(Decimal(str(options['amount'])))
                if options.get('amount') not in (None, '') else 0
            )
            gst_cents = (
                to_cents(Decimal(str(options['gst'])))
                if options.get('gst') not in (None, '') else 0
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise CommandError('Enter valid signed dollar amounts for --amount and --gst.') from exc
        source_date = None
        if options.get('source_date'):
            try:
                source_date = date.fromisoformat(options['source_date'])
            except ValueError as exc:
                raise CommandError('Enter --source-date as YYYY-MM-DD.') from exc
        plan_period = None
        if options.get('plan_period'):
            if not str(options['plan_period']).isdigit():
                raise CommandError('Pass --plan-period as the numeric CapPlanPeriod primary key.')
            plan_period = CapPlanPeriod.objects.filter(pk=int(options['plan_period'])).first()
            if plan_period is None:
                raise CommandError('CapPlanPeriod not found.')
        transaction_file = None
        if options.get('transaction_file'):
            token = str(options['transaction_file']).strip()
            if token.isdigit():
                transaction_file = TransactionFile.objects.filter(pk=int(token)).first()
            else:
                transaction_file = TransactionFile.objects.filter(file_number__iexact=token).first()
            if transaction_file is None:
                raise CommandError('Source transaction file not found. No guess was made.')
        actor = None
        if options.get('actor'):
            token = str(options['actor']).strip()
            actor = User.objects.filter(pk=int(token), role='admin').first() if token.isdigit() else None
            if actor is None:
                actor = User.objects.filter(
                    username__iexact=token, role='admin',
                ).first() or User.objects.filter(
                    email__iexact=token, role='admin',
                ).first()
            if actor is None:
                raise CommandError('--actor must identify an existing administrator account.')
        if options.get('year') and not str(options['year']).isdigit():
            raise CommandError('--year must be numeric.')
        kwargs = dict(
            source_key=options['source_key'],
            reason=options['reason'],
            operator=options['operator'],
            disposition=disposition,
            amount_cents=amount_cents,
            gst_cents=gst_cents,
            evidence_reference=options.get('evidence_reference') or '',
            source_date=source_date,
            plan_period=plan_period,
            source_transaction=transaction_file,
            source_reference=options.get('source_reference') or '',
            legacy_contribution=options.get('legacy_contribution') or None,
            legacy_file_cap_posting=options.get('legacy_posting') or None,
            legacy_payout=options.get('legacy_payout') or None,
            actor=actor,
        )
        try:
            validation_result = reconcile_legacy_cap_records(
                agent, dry_run=True, **kwargs,
            )
            if options.get('year') and validation_result['values'].get('period_start'):
                year_text = str(options['year'])
                values = validation_result['values']
                if (
                    not values['source_date'].startswith(year_text + '-')
                    and not values['period_start'].startswith(year_text + '-')
                ):
                    raise CommandError(
                        'The mapped source date/period is outside the specified '
                        '--year; review the mapping before import.'
                    )
            if dry_run:
                result = validation_result
            else:
                result = reconcile_legacy_cap_records(agent, dry_run=False, **kwargs)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if result.get('warnings'):
            for warning in result['warnings']:
                self.stdout.write(self.style.WARNING(f'WARNING: {warning}'))
        if result['already_imported']:
            mapping = result.get('mapping')
            entry = result.get('entry')
            ref = f'ledger entry #{entry.pk}' if entry is not None else (
                f'mapping #{mapping.pk}' if mapping is not None else 'existing mapping'
            )
            self.stdout.write(self.style.WARNING(
                f'Already imported/reconciled (source {options["source_key"]}): {ref} '
                f'for {agent.full_name}; no duplicate created.'
            ))
            return
        values = result['values']
        if dry_run:
            prefix = 'DRY RUN'
        elif disposition == 'opening_balance':
            prefix = 'IMPORTED'
        else:
            prefix = 'RECONCILED'
        self.stdout.write(
            f'{prefix}: {agent.full_name} (#{agent.pk}) · disposition {disposition} · '
            f'source {options["source_key"]} · pre-GST {values["amount_cents"]} cents + '
            f'GST {values["gst_cents"]} cents · source date {values["source_date"] or "unresolved"} · '
            f'transaction {values["transaction_file_id"] or values.get("source_reference") or "not linked"} · '
            f'legacy CapContribution {values["legacy_contribution_id"] or "—"} / '
            f'FileCapPosting {values["legacy_file_cap_posting_id"] or "—"} / '
            f'AgentPayout {values["legacy_payout_id"] or "—"}'
        )
        if dry_run:
            self.stdout.write(
                'Dry run only: no ledger entry or reconciliation mapping was created. '
                'Re-run with --confirm and the same choices to write the immutable mapping.'
            )
        elif disposition == 'opening_balance':
            entry = result['entry']
            mapping = result['mapping']
            self.stdout.write(self.style.SUCCESS(
                f'Imported one immutable opening ledger entry #{entry.pk} and audited '
                f'reconciliation mapping #{mapping.pk} (settlement_type=import, '
                f'idempotency_key={entry.idempotency_key}); existing legacy history '
                f'was not modified.'
            ))
        else:
            mapping = result['mapping']
            self.stdout.write(self.style.SUCCESS(
                f'Recorded immutable non-financial reconciliation mapping #{mapping.pk} '
                f'for disposition {disposition}; no ledger entry, obligation, payout, '
                f'Trust entry, credit or refund was created. Legacy history was not modified.'
            ))
