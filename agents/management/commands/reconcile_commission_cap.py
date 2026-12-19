"""Read-only, repeatable commission-cap cutover reconciliation by agent/year.

Compares legacy posted records and the cap-spec ledger/targets without writing
any data. Use separately authorized import/opening-period commands or the
payout correction workflow to resolve differences.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum

from agents.cap_engine import (
    CapLedgerEntry, CapObligation, CapPayoutReceipt, CapPlanPeriod,
    carryforward_plan_for_date, preview_cap_period_reconciliation,
    cap_spec_enabled,
)
from agents.models import (
    AgentCommissionRecord, CapContribution, FileCapPosting,
)
from transactions.models import AgentPayout
from core.money import format_cad_cents


class Command(BaseCommand):
    help = (
        'Read-only cap-spec dry-run/reconciliation by agent and calendar year: '
        'legacy paid records, terms, source mapping, tax breakdown, projections, '
        'pending differences and missing information. Never writes financial data.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--agent', dest='agent', help='AgentProfile primary key.')
        parser.add_argument('--year', dest='year', type=int, help='Calendar year (e.g. 2025).')
        parser.add_argument('--as-of', dest='as_of', help='YYYY-MM-DD evaluation date.')

    def handle(self, *args, **options):
        from agents.models import AgentProfile
        as_of = date.today()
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
        year = options.get('year') or as_of.year
        self.stdout.write(
            'Commission cap reconciliation (READ-ONLY) — '
            f'year {year}, cap_trigger_mode={_config_mode()}, '
            f'spec_active={"yes" if cap_spec_enabled() else "no"}'
        )
        self.stdout.write(
            'Legacy CapContribution/FileCapPosting remain posted facts; this command '
            'does not recalculate, overwrite, import or issue retrospective charges.'
        )
        total_agents = 0
        for agent in agents:
            total_agents += 1
            self._report_agent(agent, year, as_of)
        self.stdout.write(f'Agents checked: {total_agents}')
        self.stdout.write('No database records were created, changed or deleted.')

    def _report_agent(self, agent, year, as_of):
        self.stdout.write('')
        self.stdout.write(f'=== {agent.full_name} (#{agent.pk}) · {year} ===')
        periods = list(
            CapPlanPeriod.objects.filter(
                agent=agent, effective_from__year=year,
            ).order_by('effective_from', 'pk')
        )
        if not periods:
            synthetic = carryforward_plan_for_date(agent, date(year, 1, 1))
            if synthetic is not None:
                periods = [synthetic]
        legacy_payouts = list(AgentPayout.objects.filter(
            agent=agent, payout_date__year=year,
        ).select_related('file').order_by('payout_date', 'pk'))
        legacy_contributions = list(CapContribution.objects.filter(
            agent=agent, created_at__year=year,
        ).select_related('transaction').order_by('created_at', 'pk'))
        legacy_file_postings = list(FileCapPosting.objects.filter(
            agent=agent, posted_at__year=year,
        ).select_related('file').order_by('posted_at', 'pk'))
        legacy_records = list(AgentCommissionRecord.objects.filter(
            agent=agent, transaction__created_at__year=year,
        ).select_related('transaction').order_by('transaction__created_at', 'pk'))
        spec_ledger = list(CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start__year=year,
        ).select_related('deal').order_by('posted_at', 'pk'))
        obligations = list(CapObligation.objects.filter(
            agent=agent, cap_period_start__year=year,
        ).select_related('origin_file').order_by('origin_date', 'pk'))

        self.stdout.write(
            f'Legacy paid/recorded facts: AgentPayout {len(legacy_payouts)} '
            f'(net {format_cad_cents(sum(p.net_payout_cents for p in legacy_payouts))}) · '
            f'CapContribution {len(legacy_contributions)} '
            f'(pre-GST {format_cad_cents(sum(c.amount_cents for c in legacy_contributions))}) · '
            f'FileCapPosting {len(legacy_file_postings)} · '
            f'AgentCommissionRecord {len(legacy_records)} '
            '(legacy office split is tax-inclusive display — not treated as collected cash).'
        )
        self.stdout.write(
            f'Spec ledger posted: {len(spec_ledger)} line(s) pre-GST '
            f'{format_cad_cents(sum(e.amount_cents for e in spec_ledger))} + GST '
            f'{format_cad_cents(sum(e.gst_cents for e in spec_ledger))} = '
            f'{format_cad_cents(sum(e.amount_cents + e.gst_cents for e in spec_ledger))}. '
            f'Obligations: {len(obligations)}.'
        )
        from agents.models import LegacyCapReconciliation
        import_entries = list(CapLedgerEntry.objects.filter(
            agent=agent, settlement_type='import',
        ).select_related('deal', 'plan_period').order_by('pk'))
        legacy_mappings = list(LegacyCapReconciliation.objects.filter(
            agent=agent,
        ).select_related(
            'transaction_file', 'legacy_contribution',
            'legacy_file_cap_posting', 'legacy_payout', 'ledger_entry',
        ).order_by('pk'))
        mapped_legacy_pairs = {
            (
                str((entry.calculation_detail or {}).get('legacy_record_type') or ''),
                str((entry.calculation_detail or {}).get('legacy_record_id') or ''),
            )
            for entry in import_entries
        }
        mapped_contribution_ids = {
            mapping.legacy_contribution_id for mapping in legacy_mappings
            if mapping.legacy_contribution_id
        } | {
            int((entry.calculation_detail or {}).get('legacy_contribution_id'))
            for entry in import_entries
            if (entry.calculation_detail or {}).get('legacy_contribution_id')
            and str((entry.calculation_detail or {}).get('legacy_contribution_id')).isdigit()
        }
        mapped_posting_ids = {
            mapping.legacy_file_cap_posting_id for mapping in legacy_mappings
            if mapping.legacy_file_cap_posting_id
        } | {
            int((entry.calculation_detail or {}).get('legacy_file_cap_posting_id'))
            for entry in import_entries
            if (entry.calculation_detail or {}).get('legacy_file_cap_posting_id')
            and str((entry.calculation_detail or {}).get('legacy_file_cap_posting_id')).isdigit()
        }
        mapped_payout_ids = {
            str((entry.calculation_detail or {}).get('legacy_payout_id'))
            for entry in import_entries
            if (entry.calculation_detail or {}).get('legacy_payout_id') not in (None, '')
        } | {
            str(mapping.legacy_payout_id) for mapping in legacy_mappings
            if mapping.legacy_payout_id
        }
        unmapped_contributions = [
            item for item in legacy_contributions
            if item.pk not in mapped_contribution_ids
            and ('legacy_contribution', str(item.pk)) not in mapped_legacy_pairs
        ]
        unmapped_postings = [
            item for item in legacy_file_postings
            if item.pk not in mapped_posting_ids
            and ('legacy_file_cap_posting', str(item.pk)) not in mapped_legacy_pairs
        ]
        self.stdout.write(
            f'Opening mappings: {len(import_entries)} import ledger line(s) · '
            f'audited legacy reconciliations {len(legacy_mappings)} · '
            f'unmapped legacy CapContribution {len(unmapped_contributions)} · '
            f'unmapped legacy FileCapPosting {len(unmapped_postings)}.'
        )
        for mapping in legacy_mappings:
            refs = ', '.join(
                item for item in (
                    f'CapContribution #{mapping.legacy_contribution_id}' if mapping.legacy_contribution_id else '',
                    f'FileCapPosting #{mapping.legacy_file_cap_posting_id}' if mapping.legacy_file_cap_posting_id else '',
                    f'AgentPayout #{mapping.legacy_payout_id}' if mapping.legacy_payout_id else '',
                ) if item
            ) or mapping.source_reference or 'manual reference'
            self.stdout.write(
                f'  Reconciliation #{mapping.pk}: {mapping.disposition} · {refs} · '
                f'file {mapping.transaction_file.file_number if mapping.transaction_file else "—"} · '
                f'pre-GST {format_cad_cents(mapping.pre_gst_cents)} + GST '
                f'{format_cad_cents(mapping.gst_cents)} · source {mapping.source_key}'
            )
        if import_entries:
            self.stdout.write(
                '  Mapped opening entries: '
                + '; '.join(
                    f'ledger #{entry.pk} -> {entry.deal.file_number if entry.deal else entry.deal_key} '
                    f'{format_cad_cents(entry.amount_cents)} + GST {format_cad_cents(entry.gst_cents)} '
                    f'(source {entry.calculation_detail.get("source_key", "—")})'
                    for entry in import_entries
                )
            )
        receipt_payout_ids = set(
            CapPayoutReceipt.objects.filter(agent=agent).values_list('payout_id', flat=True)
        )
        unreconciled_payouts = [
            payout for payout in legacy_payouts
            if payout.kind == 'payout'
            and payout.pk not in receipt_payout_ids
            and str(payout.pk) not in mapped_payout_ids
            and payout.file_id not in {entry.deal_id for entry in import_entries if entry.deal_id}
        ]
        if unreconciled_payouts:
            self.stdout.write(
                '  Previously paid files without recognized spec receipt or opening mapping: '
                + ', '.join(
                    f'{payout.file.file_number} (payout #{payout.pk})'
                    for payout in unreconciled_payouts
                )
            )
        legacy_file_ids = {
            item.transaction_id for item in legacy_contributions if item.transaction_id
        } | {item.file_id for item in legacy_file_postings}
        spec_file_ids = {entry.deal_id for entry in spec_ledger if entry.deal_id}
        legacy_only = sorted(legacy_file_ids - spec_file_ids)
        spec_only = sorted(spec_file_ids - legacy_file_ids)
        if legacy_only:
            self.stdout.write(
                '  Historical legacy-only file ids without spec ledger: '
                + ', '.join(str(pk) for pk in legacy_only)
                + ' — review mapping; no retrospective charge was guessed.'
            )
        if spec_only:
            self.stdout.write(
                '  Spec ledger file ids without legacy CapContribution/FileCapPosting: '
                + ', '.join(str(pk) for pk in spec_only)
                + ' (normal when first settled in cap-spec mode).'
            )
        if not periods:
            self.stdout.write('  No effective-dated plan period covers this year — missing terms; cannot project safely.')
            return
        for period in periods:
            snapshot = (
                period if isinstance(period, dict) else {
                    'plan': period.plan,
                    'split_percentage': period.split_percentage,
                    'fixed_fee_cents': period.fixed_fee_cents,
                    'annual_cap_cents': period.annual_cap_cents,
                    'fee_after_cap_cents': period.fee_after_cap_cents,
                    'gst_rate': period.gst_rate,
                    'effective_from': period.effective_from,
                    'effective_to': period.effective_to,
                    'requested_on': period.requested_on,
                    'source_key': period.source_key,
                    'change_reason': period.change_reason,
                }
            )
            start, end = _period_dates(period)
            self.stdout.write(
                f'Period {start} – {end}: {snapshot["plan"]} '
                f'{snapshot["split_percentage"] if snapshot["plan"] == "split" else snapshot["fixed_fee_cents"]} '
                f'· cap {format_cad_cents(snapshot["annual_cap_cents"])} '
                f'· fee {format_cad_cents(snapshot["fee_after_cap_cents"])} '
                f'· GST {snapshot["gst_rate"]}'
                + (' · synthetic carry-forward preview' if isinstance(period, dict) else '')
            )
            recomputed = preview_cap_period_reconciliation(agent, period, as_of=as_of)
            targets = recomputed['targets']
            ledger = recomputed['ledger']
            pending = recomputed['pending_lines']
            target_total = sum(row['target_cents'] for row in targets)
            target_gst = sum(row['gst_cents'] for row in targets)
            posted_total = sum(e.amount_cents for e in recomputed['period_entries'])
            posted_gst = sum(e.gst_cents for e in recomputed['period_entries'])
            pending_pre = sum(line['amount_cents'] for line in pending)
            pending_gst = sum(line['gst_cents'] for line in pending)
            unposted_targets = [
                row for row in targets if str(row['key']) not in {str(k) for k in ledger}
            ]
            unposted_pre = sum(row['target_cents'] for row in unposted_targets)
            unposted_gst = sum(row['gst_cents'] for row in unposted_targets)
            ledger_deal_keys = {str(k) for k in ledger}
            ledger_target_count = sum(
                1 for row in targets if str(row['key']) in ledger_deal_keys
            )
            cents_ok = (
                target_total == posted_total + pending_pre + unposted_pre
                and target_gst == posted_gst + pending_gst + unposted_gst
            )
            counts_ok = len(targets) == ledger_target_count + len(unposted_targets)
            self.stdout.write(
                f'  Deals {len(targets)} · targets pre-GST {format_cad_cents(target_total)} '
                f'+ GST {format_cad_cents(target_gst)} · posted {format_cad_cents(posted_total)} '
                f'+ GST {format_cad_cents(posted_gst)} · pending corrections {len(pending)} '
                f'line(s) {format_cad_cents(pending_pre)} + GST {format_cad_cents(pending_gst)} · '
                f'unposted forecast {len(unposted_targets)} deal(s) {format_cad_cents(unposted_pre)} '
                f'+ GST {format_cad_cents(unposted_gst)}'
            )
            self.stdout.write(
                f'  Reconciliation check: counts {"OK" if counts_ok else "CHECK"} · '
                f'cents {"OK" if cents_ok else "CHECK"} · missing dates '
                f'{len(recomputed.get("missing_dates", []))} · missing commissions '
                f'{len(recomputed.get("missing_commissions", []))} · blockers '
                f'{len(recomputed.get("blockers", []))}'
            )
            for row in targets:
                key = row['key']
                ledger_row = next(
                    (value for k, value in ledger.items() if str(k) == str(key)),
                    None,
                )
                posted_amount = int((ledger_row or {}).get('amount_cents') or 0)
                posted_tax = int((ledger_row or {}).get('gst_cents') or 0)
                diff = int(row['target_cents']) - posted_amount
                deal = row.get('deal')
                file_number = getattr(deal, 'file_number', f'#{key}')
                self.stdout.write(
                    f'    {file_number}: {row["cap_date"]} '
                    f'commission {format_cad_cents(row["commission_cents"])} '
                    f'({row["commission_source"]}) · target {format_cad_cents(row["target_cents"])} '
                    f'+ GST {format_cad_cents(row["gst_cents"])} · toward cap '
                    f'{format_cad_cents(row["toward_cap_cents"])} · posted '
                    f'{format_cad_cents(posted_amount)} + GST {format_cad_cents(posted_tax)} · '
                    f'difference {format_cad_cents(diff)}'
                    + (' · COLLAPSED' if row['collapsed'] else '')
                )
            for blocker in recomputed.get('blockers', []):
                self.stdout.write(f'  BLOCKER: {blocker}')
            for warning in recomputed.get('warnings', []):
                self.stdout.write(f'  WARNING: {warning}')
            if not recomputed.get('blockers'):
                self.stdout.write(
                    f'  Remaining cap forecast: '
                    f'{format_cad_cents(targets[-1]["remaining_after_cents"] if targets else snapshot["annual_cap_cents"])}'
                )


def _config_mode():
    from core.models import BusinessConfig
    return BusinessConfig.get_singleton().cap_trigger_mode


def _period_dates(period):
    if isinstance(period, dict):
        return period['effective_from'], period['effective_to']
    return period.effective_from, (
        period.effective_to or date(period.effective_from.year, 12, 31)
    )
