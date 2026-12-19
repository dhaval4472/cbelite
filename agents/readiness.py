"""Read-only production readiness assessment for the commission cap spec."""
from collections import defaultdict
from datetime import date

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Count
from django.utils import timezone

from core.models import BusinessConfig


def _pending_migrations():
    try:
        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        plan = executor.migration_plan(targets)
        pending = [
            f'{migration.app_label}.{migration.name}'
            for migration, backwards in plan if not backwards
        ]
        return pending, ''
    except Exception as exc:  # pragma: no cover - defensive read-only reporting
        return [], f'Could not inspect migration state: {exc}'


def _period_end(period):
    return period.effective_to or date(period.effective_from.year, 12, 31)


def commission_cap_readiness_report(*, as_of=None):
    """Build a read-only readiness report dictionary.

    Performs only SELECTs; it never creates BusinessConfig, audit rows,
    obligations, ledger entries or any other financial record.
    """
    from agents.cap_engine import (
        CapLedgerEntry, CapObligation, CapPlanPeriod,
        _cap_date_for_file, strict_plan_for_date,
    )
    from agents.models import (
        AgentCommissionRecord, AgentProfile, CapContribution, CapDealOverride,
        FileCapPosting, LegacyCapReconciliation,
    )
    from transactions.models import AgentPayout, TransactionFile
    from transactions.services import side_agent_lists

    as_of = as_of or timezone.localdate()
    config = BusinessConfig.objects.filter(pk=1).first()
    mode = config.cap_trigger_mode if config else 'unconfirmed'
    spec_active = mode == 'condition_or_offer'
    posting_enabled = bool(config and config.posting_enabled)
    policies_configured = bool(config and config.policies_configured)
    finalisation_available = bool(config and config.finalisation_available)
    missing_policies = []
    if config is None:
        missing_policies = list(BusinessConfig.POLICY_FIELDS)
    else:
        missing_policies = [
            field for field in BusinessConfig.POLICY_FIELDS
            if not getattr(config, field)
        ]
    pending_migrations, migration_error = _pending_migrations()
    blockers = []
    warnings = []
    if migration_error:
        blockers.append(migration_error)
    elif pending_migrations:
        blockers.append(
            'Pending database migrations must be applied before activation: '
            + ', '.join(pending_migrations)
        )
    if config is None:
        blockers.append('BusinessConfig is missing; financial policies are not configured.')
    elif missing_policies:
        blockers.append(
            'Required financial configuration is incomplete: '
            + ', '.join(missing_policies)
            + '. Confirm these policies before activation.'
        )

    agents = list(AgentProfile.objects.all().order_by('pk'))
    active_agents = [agent for agent in agents if agent.status == 'active']
    periods_by_agent = defaultdict(list)
    for period in CapPlanPeriod.objects.all().order_by('agent_id', 'effective_from', 'pk'):
        periods_by_agent[period.agent_id].append(period)
    agents_with_periods = sorted(agent_id for agent_id, rows in periods_by_agent.items() if rows)
    missing_period_agents = []
    for agent in active_agents:
        if strict_plan_for_date(agent, as_of) is None:
            missing_period_agents.append(agent)
    if missing_period_agents:
        blockers.append(
            f'{len(missing_period_agents)} active agent(s) have no effective-dated '
            f'commission plan period covering {as_of}: '
            + ', '.join(f'{agent.full_name} (#{agent.pk})' for agent in missing_period_agents)
            + '. Import/confirm plan periods before activation.'
        )

    overlapping = []
    invalid_periods = []
    for agent_id, rows in periods_by_agent.items():
        ordered = sorted(rows, key=lambda item: (item.effective_from, item.pk))
        for period in ordered:
            end = _period_end(period)
            if end < period.effective_from:
                invalid_periods.append((period, 'end date precedes start date'))
            if period.plan == 'split' and period.split_percentage is None:
                invalid_periods.append((period, 'split percentage missing'))
            if min(period.fixed_fee_cents, period.annual_cap_cents, period.fee_after_cap_cents) < 0:
                invalid_periods.append((period, 'negative money term'))
            try:
                rate = period.gst_rate
                if rate is None or rate < 0 or rate > 1:
                    invalid_periods.append((period, 'GST rate outside 0–1'))
            except Exception:
                invalid_periods.append((period, 'invalid GST rate'))
        for index, period in enumerate(ordered):
            end = _period_end(period)
            for other in ordered[index + 1:]:
                if other.effective_from <= end:
                    overlapping.append((period, other))
                else:
                    break
    if invalid_periods:
        blockers.append(
            f'{len(invalid_periods)} commission plan period(s) have invalid terms: '
            + '; '.join(
                f'period #{period.pk} ({period.agent.full_name}): {reason}'
                for period, reason in invalid_periods[:8]
            )
        )
    if overlapping:
        blockers.append(
            f'{len(overlapping)} overlapping commission plan period pair(s): '
            + '; '.join(
                f'#{a.pk} and #{b.pk} for {a.agent.full_name}'
                for a, b in overlapping[:8]
            )
        )

    # Missing qualifying dates on represented active/sold approved files.
    files = list(
        TransactionFile.objects.filter(
            review_status='approved', status__in=['active', 'sold'],
        ).exclude(status='void').select_related(
            'agent', 'buyer_agent', 'seller_agent',
        ).prefetch_related('agent_assignments__agent').order_by('pk')
    )
    missing_date_refs = []
    for transaction_file in files:
        participants = []
        for members in side_agent_lists(transaction_file).values():
            for member in members:
                if member is not None and all(member.pk != item.pk for item in participants):
                    participants.append(member)
        if not participants:
            participants = [transaction_file.agent]
        for agent in participants:
            if agent is None or agent.status != 'active':
                continue
            override = CapDealOverride.objects.filter(
                file=transaction_file, agent=agent,
            ).first()
            cap_date, _source, warning = _cap_date_for_file(
                transaction_file, agent, override=override,
            )
            if cap_date is None:
                missing_date_refs.append(
                    f'{transaction_file.file_number} ({agent.full_name}): '
                    f'{warning or "missing qualifying date"}'
                )
    if missing_date_refs:
        blockers.append(
            f'{len(missing_date_refs)} active/sold approved file allocation(s) are '
            'missing a confirmed qualifying date. Enter confirmed removal/acceptance '
            'dates before activation. Examples: ' + ' | '.join(missing_date_refs[:5])
        )

    # Legacy history mapping / recognition. One LegacyCapReconciliation row can
    # recognize a paired CapContribution + FileCapPosting as one economic event,
    # or record an audited non-financial disposition (uncollected charge,
    # forecast, duplicate reference, zero-value posting or cancelled target zero).
    import_entries = list(CapLedgerEntry.objects.filter(
        settlement_type='import',
    ).select_related('agent', 'deal').order_by('pk'))
    legacy_mappings = list(LegacyCapReconciliation.objects.select_related(
        'agent', 'transaction_file', 'legacy_contribution',
        'legacy_file_cap_posting', 'legacy_payout', 'ledger_entry',
    ).order_by('pk'))
    imported_legacy_ids = {
        (str((entry.calculation_detail or {}).get('legacy_record_type') or ''),
         str((entry.calculation_detail or {}).get('legacy_record_id') or ''))
        for entry in import_entries
    }
    mapped_contribution_ids = {
        mapping.legacy_contribution_id for mapping in legacy_mappings
        if mapping.legacy_contribution_id
    } | {
        int(detail['legacy_contribution_id'])
        for detail in ((entry.calculation_detail or {}) for entry in import_entries)
        if detail.get('legacy_contribution_id') and str(detail['legacy_contribution_id']).isdigit()
    }
    mapped_posting_ids = {
        mapping.legacy_file_cap_posting_id for mapping in legacy_mappings
        if mapping.legacy_file_cap_posting_id
    } | {
        int(detail['legacy_file_cap_posting_id'])
        for detail in ((entry.calculation_detail or {}) for entry in import_entries)
        if detail.get('legacy_file_cap_posting_id') and str(detail['legacy_file_cap_posting_id']).isdigit()
    }
    imported_legacy_payout_ids = {
        str((entry.calculation_detail or {}).get('legacy_payout_id'))
        for entry in import_entries
        if (entry.calculation_detail or {}).get('legacy_payout_id') not in (None, '')
    } | {
        str(mapping.legacy_payout_id) for mapping in legacy_mappings
        if mapping.legacy_payout_id
    }
    imported_deal_ids = {entry.deal_id for entry in import_entries if entry.deal_id} | {
        mapping.transaction_file_id for mapping in legacy_mappings
        if mapping.transaction_file_id
    }
    legacy_contributions = list(CapContribution.objects.select_related(
        'agent', 'transaction',
    ).order_by('pk'))
    unmapped_contributions = []
    for contribution in legacy_contributions:
        mapped = (
            contribution.pk in mapped_contribution_ids
            or ('legacy_contribution', str(contribution.pk)) in imported_legacy_ids
        )
        if not mapped:
            unmapped_contributions.append(contribution)
    legacy_postings = list(FileCapPosting.objects.select_related(
        'agent', 'file',
    ).order_by('pk'))
    unmapped_postings = []
    for posting in legacy_postings:
        mapped = (
            posting.pk in mapped_posting_ids
            or ('legacy_file_cap_posting', str(posting.pk)) in imported_legacy_ids
        )
        if not mapped:
            unmapped_postings.append(posting)
    if unmapped_contributions or unmapped_postings:
        contribution_total = sum(item.amount_cents or 0 for item in unmapped_contributions)
        blockers.append(
            f'Legacy cap history requires mapping/reconciliation: '
            f'{len(unmapped_contributions)} legacy CapContribution record(s) '
            f'(pre-GST {contribution_total} cents) and '
            f'{len(unmapped_postings)} legacy FileCapPosting record(s) have no '
            'audited reconciliation mapping. Review evidence and use '
            'import_opening_cap_balance (financial opening_balance only for genuinely '
            'collected funds, or a non-financial disposition such as uncollected_charge, '
            'forecast, duplicate_reference, zero_value or cancelled_transaction); '
            'legacy rows were not changed.'
        )
    nonfinancial_mappings = [
        mapping for mapping in legacy_mappings if mapping.disposition != 'opening_balance'
    ]
    if legacy_mappings:
        disposition_counts = defaultdict(int)
        for mapping in legacy_mappings:
            disposition_counts[mapping.disposition] += 1
        warnings.append(
            f'Audited legacy reconciliation mappings recorded: {len(legacy_mappings)} '
            f'({", ".join(f"{key}={value}" for key, value in sorted(disposition_counts.items()))}); '
            f'{len(nonfinancial_mappings)} non-financial mapping(s) create no ledger '
            'charge, obligation, payout, Trust entry, credit or refund.'
        )
    cancelled_mappings = [
        mapping for mapping in legacy_mappings
        if mapping.disposition == 'cancelled_transaction'
    ]
    if cancelled_mappings:
        warnings.append(
            f'{len(cancelled_mappings)} cancelled-transaction legacy reconciliation '
            'mapping(s) reconcile targets to zero non-financially; no refund or credit '
            'was issued automatically.'
        )

    # Opening mappings must agree with the chronological spec targets; do not
    # let unresolved historical differences enter a future payout silently.
    from agents.cap_engine import preview_cap_period_reconciliation
    import_period_keys = sorted({
        (entry.agent_id, entry.cap_period_start, entry.cap_period_end)
        for entry in import_entries
        if entry.agent_id and entry.cap_period_start and entry.cap_period_end
    })
    mapping_discrepancies = []
    for agent_id, period_start, period_end in import_period_keys:
        agent_obj = AgentProfile.objects.filter(pk=agent_id).first()
        period_obj = CapPlanPeriod.objects.filter(
            agent_id=agent_id, effective_from=period_start,
        ).first()
        if agent_obj is None or period_obj is None:
            mapping_discrepancies.append(
                f'agent #{agent_id} {period_start}–{period_end}: missing plan period'
            )
            continue
        try:
            reconciled = preview_cap_period_reconciliation(agent_obj, period_obj)
        except Exception as exc:  # pragma: no cover - defensive
            mapping_discrepancies.append(
                f'{agent_obj.full_name} {period_start}–{period_end}: {exc}'
            )
            continue
        if reconciled.get('pending_lines'):
            mapping_discrepancies.append(
                f'{agent_obj.full_name} {period_start}–{period_end}: '
                f'{len(reconciled["pending_lines"])} pending cap difference line(s), '
                f'net pre-GST {reconciled.get("pending_pre_gst_cents", 0)} cents + '
                f'GST {reconciled.get("pending_gst_cents", 0)} cents'
            )
    if mapping_discrepancies:
        blockers.append(
            f'{len(mapping_discrepancies)} historical opening mapping period(s) '
            'have unresolved cap target/ledger discrepancies: '
            + '; '.join(mapping_discrepancies[:8])
            + '. Review the read-only reconciliation before activation; no '
            'retrospective charge is posted automatically.'
        )

    legacy_payouts = list(AgentPayout.objects.filter(kind='payout').select_related(
        'file', 'agent',
    ).order_by('payout_date', 'pk'))
    from agents.models import CapPayoutReceipt
    receipt_payout_ids = set(
        CapPayoutReceipt.objects.values_list('payout_id', flat=True)
    )
    spec_settled_deal_ids = set(
        CapLedgerEntry.objects.exclude(settlement_type='import').values_list(
            'deal_id', flat=True,
        )
    )
    unreconciled_paid_payouts = []
    for payout in legacy_payouts:
        if payout.pk in receipt_payout_ids:
            continue
        if str(payout.pk) in imported_legacy_payout_ids:
            continue
        if payout.file_id in imported_deal_ids:
            continue
        if payout.file_id in spec_settled_deal_ids:
            continue
        unreconciled_paid_payouts.append(payout)
    if unreconciled_paid_payouts:
        blockers.append(
            f'{len(unreconciled_paid_payouts)} previously paid file(s) have no '
            'recognized settlement history (no spec receipt and no opening cap '
            'mapping). Review/import them so activation cannot charge or pay them '
            'again: ' + ', '.join(
                f'{payout.file.file_number} (payout #{payout.pk})'
                for payout in unreconciled_paid_payouts[:8]
            )
        )

    # Outstanding obligations (reported; tracked obligations are allowed to be
    # carried into spec mode once history is mapped).
    obligations = list(CapObligation.objects.select_related(
        'agent', 'origin_file',
    ).order_by('origin_date', 'pk'))
    open_invoices = [item for item in obligations if item.direction == 'receivable' and item.remaining_cents > 0]
    open_credits = [item for item in obligations if item.direction == 'payable' and item.remaining_cents > 0]
    if open_invoices:
        warnings.append(
            f'Outstanding cap invoices: {len(open_invoices)} totaling '
            f'{sum(item.remaining_cents for item in open_invoices)} cents remaining.'
        )
    if open_credits:
        warnings.append(
            f'Outstanding cap credits: {len(open_credits)} totaling '
            f'{sum(item.remaining_cents for item in open_credits)} cents remaining.'
        )

    # Commission-basis / collection mismatch review on active approved files.
    basis_discrepancies = []
    collection_mismatches = []
    if config is not None and policies_configured:
        from agents.reconciliation import commission_reconciliation
        for transaction_file in files:
            if transaction_file.status not in {'active', 'sold'}:
                continue
            try:
                recon = commission_reconciliation(transaction_file)
            except Exception as exc:  # pragma: no cover - defensive
                warnings.append(
                    f'Could not reconcile {transaction_file.file_number}: {exc}'
                )
                continue
            difference = recon.get('billing_difference_cents')
            if difference not in (None, 0) or (recon.get('reconciliation_blockers') and any(
                'allocation' in item.lower() or 'different from the saved billing' in item.lower()
                for item in recon.get('reconciliation_blockers', [])
            )):
                basis_discrepancies.append(transaction_file)
            if (
                (recon.get('outstanding_collection_cents') or 0) > 0
                or (recon.get('overcollection_cents') or 0) > 0
            ):
                collection_mismatches.append(transaction_file)
    if basis_discrepancies:
        blockers.append(
            f'{len(basis_discrepancies)} active approved file(s) have an unresolved '
            'commission-basis discrepancy between saved Billing, effective actual '
            'commission and/or agent allocations: '
            + ', '.join(item.file_number for item in basis_discrepancies[:8])
            + '. Reconcile billing before activation.'
        )
    if collection_mismatches:
        warnings.append(
            f'{len(collection_mismatches)} active approved file(s) currently show '
            'a commission collection difference (outstanding or excess). Payout '
            'validation will keep blocking affected payouts until resolved.'
        )

    warnings.append(
        'Collection policy: '
        + ('ON' if bool(config and config.cap_collection_policy_enabled) else 'OFF')
        + f'; due days: {int(config.cap_collection_due_days) if config else 30}. '
        'This optional policy is separate from cap-spec activation.'
    )
    if not posting_enabled:
        warnings.append(
            'Financial posting is disabled (posting_enabled=False). Activation does '
            'not enable posting; payouts remain blocked until explicitly configured.'
        )
    warnings.append(
        'Legacy history inspected only: '
        f'{len(legacy_contributions)} CapContribution, {len(legacy_postings)} '
        f'FileCapPosting, {len(legacy_payouts)} AgentPayout, '
        f'{len(AgentCommissionRecord.objects.all())} AgentCommissionRecord row(s) preserved.'
    )
    return {
        'as_of': as_of,
        'current_mode': mode,
        'spec_active': spec_active,
        'posting_enabled': posting_enabled,
        'policies_configured': policies_configured,
        'finalisation_available': finalisation_available,
        'missing_policy_fields': missing_policies,
        'pending_migrations': pending_migrations,
        'migration_error': migration_error,
        'agents_total': len(agents),
        'active_agents_count': len(active_agents),
        'agents_with_periods_count': len(agents_with_periods),
        'agents_missing_periods': [
            {'id': agent.pk, 'name': agent.full_name} for agent in missing_period_agents
        ],
        'overlapping_period_count': len(overlapping),
        'invalid_period_count': len(invalid_periods),
        'missing_qualifying_date_count': len(missing_date_refs),
        'missing_qualifying_date_examples': missing_date_refs[:5],
        'legacy_contributions_count': len(legacy_contributions),
        'legacy_file_postings_count': len(legacy_postings),
        'legacy_payouts_count': len(legacy_payouts),
        'unmapped_legacy_contributions': len(unmapped_contributions),
        'unmapped_legacy_postings': len(unmapped_postings),
        'legacy_contribution_cents': sum(item.amount_cents or 0 for item in unmapped_contributions),
        'unreconciled_paid_files_count': len(unreconciled_paid_payouts),
        'imported_opening_mappings_count': len(import_entries),
        'legacy_reconciliations_count': len(legacy_mappings),
        'nonfinancial_legacy_reconciliations_count': len(nonfinancial_mappings),
        'cancelled_legacy_reconciliations_count': len(cancelled_mappings),
        'outstanding_invoice_count': len(open_invoices),
        'outstanding_invoice_cents': sum(item.remaining_cents for item in open_invoices),
        'outstanding_credit_count': len(open_credits),
        'outstanding_credit_cents': sum(item.remaining_cents for item in open_credits),
        'mapping_discrepancy_count': len(mapping_discrepancies),
        'commission_basis_discrepancy_count': len(basis_discrepancies),
        'collection_mismatch_count': len(collection_mismatches),
        'collection_policy_enabled': bool(config and config.cap_collection_policy_enabled),
        'collection_due_days': int(config.cap_collection_due_days) if config else 30,
        'blockers': list(dict.fromkeys(blockers)),
        'warnings': list(dict.fromkeys(warnings)),
        'ready': not blockers,
    }
