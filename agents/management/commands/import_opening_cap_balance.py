"""Explicit audited mapping of previously collected legacy cap balances.

Defaults to a read-only dry run. Requires --confirm to append an immutable
CapLedgerEntry(settlement_type='import'); existing legacy records are never
modified. Repeat runs with the same stable --source-key are idempotent.
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from agents.cap_engine import CapPlanPeriod, import_opening_cap_balance
from agents.models import AgentProfile
from accounts.models import User
from core.money import to_cents
from transactions.models import TransactionFile


class Command(BaseCommand):
    help = (
        'Explicit audited historical opening cap-balance mapping with dry-run, '
        'source transaction reference, signed pre-GST/GST amounts, stable source '
        'identity and duplicate prevention. Existing legacy rows stay unchanged.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--agent', required=True, help='AgentProfile primary key.')
        parser.add_argument('--source-key', required=True, help='Stable source identity; repeat runs return the existing mapping.')
        parser.add_argument('--amount', required=True, help='Signed pre-GST amount in dollars, e.g. 4202.89 or -100.00.')
        parser.add_argument('--gst', required=True, help='Separately identified signed GST in dollars, e.g. 210.14 or 0.00.')
        parser.add_argument('--year', help='Calendar year cross-check for the mapped cap period.')
        parser.add_argument('--plan-period', help='Explicit CapPlanPeriod primary key covering the source date.')
        parser.add_argument('--source-date', help='YYYY-MM-DD source transaction qualifying date.')
        parser.add_argument('--transaction-file', help='Source TransactionFile id or file number.')
        parser.add_argument('--source-reference', default='', help='Reference text when no portal transaction exists.')
        parser.add_argument('--legacy-contribution', help='Legacy CapContribution primary key being mapped.')
        parser.add_argument('--legacy-posting', help='Legacy FileCapPosting primary key being mapped.')
        parser.add_argument('--legacy-payout', help='Legacy AgentPayout primary key whose file is being mapped.')
        parser.add_argument('--reason', required=True, help='Required reconciliation reason.')
        parser.add_argument('--operator', required=True, help='Required operator name/details for the audit trail.')
        parser.add_argument('--actor', help='Optional administrator user id/username/email for AuditLog attribution.')
        parser.add_argument('--dry-run', action='store_true', help='Show the proposed mapping without writing (default).')
        parser.add_argument('--confirm', action='store_true', help='Write the immutable opening mapping.')

    def handle(self, *args, **options):
        if options['dry_run'] and options['confirm']:
            raise CommandError('Choose either --dry-run or --confirm, not both.')
        dry_run = not options['confirm']
        legacy_refs = [
            ('legacy_contribution', options.get('legacy_contribution')),
            ('legacy_file_cap_posting', options.get('legacy_posting')),
            ('legacy_payout', options.get('legacy_payout')),
        ]
        provided = [(kind, value) for kind, value in legacy_refs if value]
        if len(provided) > 1:
            raise CommandError('Choose at most one of --legacy-contribution, --legacy-posting or --legacy-payout.')
        legacy_record_type, legacy_record_id = provided[0] if provided else ('', None)
        if legacy_record_type == 'legacy_payout' and legacy_record_id:
            # The legacy payout id is passed as legacy_record_id too so the
            # service stores both legacy_record_id and legacy_payout_id.
            pass
        try:
            agent = AgentProfile.objects.get(pk=int(options['agent']))
        except (AgentProfile.DoesNotExist, TypeError, ValueError) as exc:
            raise CommandError('AgentProfile not found.') from exc
        try:
            amount_cents = to_cents(Decimal(str(options['amount'])))
            gst_cents = to_cents(Decimal(str(options['gst'])))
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
            amount_cents=amount_cents,
            gst_cents=gst_cents,
            reason=options['reason'],
            operator=options['operator'],
            source_date=source_date,
            plan_period=plan_period,
            source_transaction=transaction_file,
            source_reference=options.get('source_reference') or '',
            legacy_record_type=legacy_record_type,
            legacy_record_id=legacy_record_id,
            legacy_payout_id=(legacy_record_id if legacy_record_type == 'legacy_payout' else None),
            actor=actor,
        )
        try:
            validation_result = import_opening_cap_balance(agent, dry_run=True, **kwargs)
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
                result = import_opening_cap_balance(agent, dry_run=False, **kwargs)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if result['already_imported']:
            entry = result['entry']
            self.stdout.write(self.style.WARNING(
                f'Already imported (source {options["source_key"]}): ledger entry '
                f'#{entry.pk} for {agent.full_name}; no duplicate created.'
            ))
            return
        values = result['values']
        prefix = 'DRY RUN' if dry_run else 'IMPORTED'
        self.stdout.write(
            f'{prefix}: {agent.full_name} (#{agent.pk}) · source {options["source_key"]} · '
            f'pre-GST {values["amount_cents"]} cents + GST {values["gst_cents"]} cents · '
            f'period {values["period_start"]} – {values["period_end"]} · source date '
            f'{values["source_date"]} · transaction {values["deal_id"] or values.get("source_key")}'
        )
        if dry_run:
            self.stdout.write(
                'Dry run only: no ledger entry was created. Re-run with --confirm '
                'and the same choices to append the immutable opening mapping.'
            )
        else:
            entry = result['entry']
            self.stdout.write(self.style.SUCCESS(
                f'Imported immutable opening mapping ledger entry #{entry.pk} '
                f'(settlement_type=import, idempotency_key={entry.idempotency_key}); '
                'existing legacy history was not modified.'
            ))
