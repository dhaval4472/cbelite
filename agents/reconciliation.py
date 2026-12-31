"""Canonical commission reconciliation shared by Billing, previews and commands.

One read-only service answers the commission-basis question for a file:
saved billing commission, per-agent effective pre-GST/GST/total amounts,
required collection, eligible confirmed collection, outstanding or excess
collection and whether payout is supported.  All money is integer cents.
"""
from datetime import date

from core.money import format_cad_cents

PAYOUT_MISMATCH_MESSAGE = (
    'The actual commission exceeds the confirmed commission collection. '
    'Reconcile billing and record the outstanding commission before processing '
    'this payout.'
)
BILLING_RECONCILE_MESSAGE = (
    'The actual commission differs from the saved billing commission. '
    'Reconcile Billing before processing this payout.'
)


def _safe_get_period(agent, cap_date):
    if cap_date is None:
        return None
    from agents.cap_engine import carryforward_plan_for_date
    return carryforward_plan_for_date(agent, cap_date, create=False)


def commission_reconciliation(transaction_file, *, sides=None):
    """Return the canonical commission reconciliation for one file.

    Read-only: never creates, edits or deletes any financial record.
    """
    from agents.cap_engine import (
        _cap_date_for_file, effective_commission_amounts, get_deal_share,
    )
    from agents.models import (
        CapDealOverride, CapObligation, CapObligationSettlement,
        CapPayoutReceipt,
    )
    from billing.services import (
        billing_sides_summary, billing_totals_summary,
        buyer_resale_seller_optional, represented_sides,
    )
    from transactions.models import (
        AgentPayout, CommissionPayoutState, NonTrustReceipt, TrustPayout,
    )
    from transactions.services import (
        WORKFLOW_BUYER_RESALE, WORKFLOW_BUYER_NEW_HOME,
        WORKFLOW_DUAL_RESALE, WORKFLOW_SELLER_RESALE, WORKFLOW_SHAY_DUAL,
        WORKFLOW_SHAY_SELLER, side_agent_lists, transaction_workflow,
    )

    workflow = transaction_workflow(transaction_file)
    sides_summary = sides if sides is not None else billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides_summary)
    represented = represented_sides(transaction_file)
    side_lists = side_agent_lists(transaction_file)

    side_rows = {}
    saved_rep_commission = saved_rep_gst = saved_rep_total = 0
    outside_commission = outside_gst = outside_total = 0
    billing_blockers = []
    for side_name in ('buyer', 'seller'):
        data = sides_summary.get(side_name, {})
        values = data.get('values', {})
        state = values.get('state')
        commission_cents = values.get('commission_cents')
        gst_cents = values.get('gst_cents')
        total_cents = values.get('total_cents')
        is_represented = side_name in represented
        saved_ok = (
            state == 'draft' and commission_cents is not None
            and gst_cents is not None and total_cents is not None
        )
        row = {
            'side': side_name,
            'represented': is_represented,
            'state': state or '',
            'complete': bool(saved_ok),
            'commission_cents': int(commission_cents) if saved_ok else None,
            'gst_cents': int(gst_cents) if saved_ok else None,
            'total_cents': int(total_cents) if saved_ok else None,
            'reason': values.get('reason') or '',
            'agents': [member.pk for member in side_lists.get(side_name, [])]
            if is_represented else [],
        }
        side_rows[side_name] = row
        if is_represented:
            if saved_ok:
                saved_rep_commission += int(commission_cents)
                saved_rep_gst += int(gst_cents)
                saved_rep_total += int(total_cents)
            else:
                billing_blockers.append(
                    f'{transaction_file.file_number}: Billing figures are incomplete '
                    f'for the stated {side_name} side.'
                )
        else:
            # Opposite brokerage share is excluded from our agent payout basis;
            # keep it separately visible for reconciliation context.
            if saved_ok:
                outside_commission += int(commission_cents)
                outside_gst += int(gst_cents)
                outside_total += int(total_cents)
            elif (
                (transaction_file.deal_type or 'resale') != 'new_home'
                and state != 'draft'
                and not (
                    side_name == 'seller'
                    and buyer_resale_seller_optional(transaction_file)
                    and state == 'empty'
                )
            ):
                billing_blockers.append(
                    f'{transaction_file.file_number}: Billing figures are incomplete '
                    f'for the opposite {side_name} side.'
                )

    seen_agents = []
    for side_name in ('buyer', 'seller'):
        if side_name not in represented:
            continue
        for agent in side_lists.get(side_name, []):
            if agent is not None and all(agent.pk != item.pk for item in seen_agents):
                seen_agents.append(agent)
    seen_agents.sort(key=lambda item: item.pk)

    agent_rows = []
    effective_commission = effective_gst = effective_total = 0
    allocation_ok = True
    effective_complete = True
    for agent in seen_agents:
        override = CapDealOverride.objects.filter(
            file=transaction_file, agent=agent,
        ).first()
        share = get_deal_share(transaction_file, agent)
        agent_side_names = [
            name for name in ('buyer', 'seller')
            if agent in side_lists.get(name, [])
        ]
        cap_date, cap_source, cap_warning = _cap_date_for_file(
            transaction_file, agent, override=override,
        )
        period = _safe_get_period(agent, cap_date)
        effective = effective_commission_amounts(share, override, period)
        blockers = []
        blockers.extend(share.get('allocation_errors') or [])
        if share.get('waived_sides'):
            blockers.append(
                f'{transaction_file.file_number}: split waiver for '
                f'{", ".join(share["waived_sides"])} side(s) has unresolved GST/cap '
                'treatment. Resolve the waiver policy before this posting; no cap '
                'credit was invented and no waived share was silently billed.'
            )
        if not share.get('complete'):
            if share.get('incomplete_sides'):
                blockers.append(
                    f'{transaction_file.file_number}: Billing figures are incomplete '
                    f'for {", ".join(share["incomplete_sides"])} side(s).'
                )
            elif not blockers and not share.get('participates'):
                blockers.append(
                    f'{transaction_file.file_number}: this agent does not represent '
                    'a side of this file.'
                )
        if cap_date is None and cap_warning:
            blockers.append(cap_warning)
        if blockers:
            effective_complete = False
            if share.get('allocation_errors'):
                allocation_ok = False
        if share.get('complete'):
            effective_commission += int(effective['gross_cents'] or 0)
            effective_gst += int(effective['gst_cents'] or 0)
            effective_total += int(effective['total_cents'] or 0)
        agent_rows.append({
            'agent': agent,
            'agent_id': agent.pk,
            'sides': agent_side_names,
            'sides_label': ' + '.join(name.title() for name in agent_side_names) or '—',
            'share': share,
            'expected_commission_cents': effective.get('expected_cents'),
            'actual_commission_cents': effective.get('actual_cents'),
            'base_billing_commission_cents': share.get('gross_before_gst_cents'),
            'base_billing_gst_cents': share.get('gst_cents'),
            'base_billing_total_cents': share.get('total_cents'),
            'effective_commission_cents': effective.get('gross_cents'),
            'effective_gst_cents': effective.get('gst_cents'),
            'effective_total_cents': effective.get('total_cents'),
            'effective_commission_source': effective.get('source'),
            'gst_rate': effective.get('gst_rate'),
            'qualifying_date': cap_date,
            'qualifying_date_source': cap_source,
            'period': period,
            'override': override,
            'waived_sides': share.get('waived_sides') or [],
            'allocation_summary': share.get('allocation_summary') or '',
            'blockers': list(dict.fromkeys(blockers)),
        })

    # Existing collection / trust prerequisites remain authoritative and are
    # evaluated with the effective required collection for buyer collection.
    collection_prereq = _collection_prerequisites(
        transaction_file, workflow=workflow,
        required_cents=effective_total if effective_complete else None,
    )
    transfer_rows = []
    receipt_rows = []
    eligible_transfer_cents = 0
    eligible_receipt_cents = 0
    collection_date = None

    for payout in TrustPayout.objects.filter(
        file=transaction_file, payment_type='brokerage_account',
    ).order_by('date_paid', 'pk'):
        collected_on = payout.ledger_date
        reversed_ = bool(payout.has_reversal)
        eligible = bool(payout.is_posted and collected_on and not payout.is_void
                        and not reversed_ and payout.amount_cents > 0)
        row = {
            'id': payout.pk,
            'kind': 'trust_transfer',
            'date': collected_on,
            'amount_cents': abs(int(payout.amount_cents or 0)),
            'reference': payout.reference or '',
            'paid_to': payout.paid_to or '',
            'eligible': eligible,
            'reversed': reversed_,
            'void': bool(payout.is_void),
        }
        transfer_rows.append(row)
        if eligible:
            eligible_transfer_cents += row['amount_cents']

    for receipt in NonTrustReceipt.objects.filter(file=transaction_file).order_by(
        'received_on', 'pk',
    ):
        eligible = (
            receipt.source == 'buyer_commission'
            and (receipt.amount_cents or 0) > 0
        )
        row = {
            'id': receipt.pk,
            'kind': 'non_trust_receipt',
            'date': receipt.collected_on,
            'amount_cents': int(receipt.amount_cents or 0),
            'reference': receipt.reference or '',
            'source': receipt.source,
            'eligible': eligible,
            'reversed': False,
            'void': False,
        }
        receipt_rows.append(row)
        if eligible:
            eligible_receipt_cents += row['amount_cents']

    trust_workflows = {
        WORKFLOW_BUYER_NEW_HOME, WORKFLOW_SELLER_RESALE,
        WORKFLOW_DUAL_RESALE, WORKFLOW_SHAY_SELLER, WORKFLOW_SHAY_DUAL,
    }
    if workflow == WORKFLOW_BUYER_RESALE:
        confirmed_collection = eligible_receipt_cents
        eligible_sources = [row for row in receipt_rows if row['eligible']]
        if (effective_total if effective_complete else 0) > 0:
            cumulative = 0
            for row in sorted(
                eligible_sources, key=lambda item: (item['date'], item['id']),
            ):
                cumulative += row['amount_cents']
                if cumulative >= effective_total:
                    collection_date = row['date']
                    break
    elif workflow in trust_workflows:
        confirmed_collection = eligible_transfer_cents
        eligible_sources = [row for row in transfer_rows if row['eligible']]
        if eligible_sources:
            collection_date = max(
                row['date'] for row in eligible_sources if row['date'] is not None
            )
    else:
        confirmed_collection = 0
        eligible_sources = []
    eligible_sources = sorted(
        eligible_sources, key=lambda row: (row['kind'], row['date'] or date.min, row['id']),
    )

    required_collection = effective_total if effective_complete else None
    agent_ids = [item['agent_id'] for item in agent_rows]
    previously_applied = sum(
        int(item.amount_cents or 0)
        for item in CapObligationSettlement.objects.filter(
            obligation__agent_id__in=agent_ids or [-1],
        )
    ) if agent_ids else 0
    outstanding = (
        max(0, int(required_collection) - int(confirmed_collection))
        if required_collection is not None else 0
    )
    overcollection = (
        max(0, int(confirmed_collection) - int(required_collection))
        if required_collection is not None else 0
    )
    billing_difference = (
        int(effective_total) - int(saved_rep_total)
        if effective_complete else None
    )
    collection_blockers = list(billing_blockers)
    for blocker in collection_prereq.get('blockers') or []:
        if blocker not in collection_blockers:
            collection_blockers.append(blocker)
    reconciliation_blockers = []
    for row in agent_rows:
        for blocker in row['blockers']:
            if blocker not in reconciliation_blockers:
                reconciliation_blockers.append(blocker)
    warnings = []
    if required_collection is not None and outstanding > 0:
        blocker = PAYOUT_MISMATCH_MESSAGE
        if blocker not in reconciliation_blockers:
            reconciliation_blockers.append(blocker)
    elif (
        required_collection is not None and billing_difference is not None
        and billing_difference > 0
    ):
        # Billing saved commission is lower than the effective commission even
        # if some other receipt exists; Billing must be reconciled first.
        if BILLING_RECONCILE_MESSAGE not in reconciliation_blockers:
            reconciliation_blockers.append(BILLING_RECONCILE_MESSAGE)
    if billing_difference is not None and billing_difference < 0:
        warnings.append(
            'Billing and the effective actual commission differ by '
            f'{format_cad_cents(abs(billing_difference))}: effective commission '
            f'is lower than the saved billing commission. Reconcile the billing '
            'and excess collection through the approved workflow; no refund, '
            'credit or brokerage income was created automatically.'
        )
    if overcollection > 0:
        warnings.append(
            'Confirmed commission collection exceeds the effective commission by '
            f'{format_cad_cents(overcollection)}. Resolve the excess through the '
            'existing Trust/refund or return workflow; it was not automatically '
            'classified as brokerage income or refunded.'
        )
    all_blockers = []
    for blocker in list(collection_blockers) + list(reconciliation_blockers):
        if blocker not in all_blockers:
            all_blockers.append(blocker)

    existing_payouts = list(AgentPayout.objects.filter(
        file=transaction_file, kind='payout',
    ).order_by('payout_date', 'pk'))
    open_invoices = list(CapObligation.objects.filter(
        origin_file=transaction_file, direction='receivable',
    ))
    open_credits = list(CapObligation.objects.filter(
        origin_file=transaction_file, direction='payable',
    ))
    unresolved_invoices = [item for item in open_invoices if item.remaining_cents > 0]
    unresolved_credits = [item for item in open_credits if item.remaining_cents > 0]
    receipt_exists = CapPayoutReceipt.objects.filter(file=transaction_file).exists()
    if existing_payouts and (receipt_exists or workflow not in trust_workflows | {WORKFLOW_BUYER_RESALE}):
        status_key = 'payment_recorded'
        status_label = 'Payment recorded'
    elif unresolved_invoices:
        status_key = 'invoice_outstanding'
        status_label = 'Invoice outstanding'
    elif unresolved_credits:
        status_key = 'credit_outstanding'
        status_label = 'Credit outstanding'
    elif outstanding > 0:
        status_key = 'collection_outstanding'
        status_label = 'Collection outstanding'
    elif all_blockers:
        status_key = 'reconciliation_required'
        status_label = 'Reconciliation required'
    elif billing_difference or overcollection:
        status_key = 'reconciliation_required'
        status_label = 'Reconciliation required'
    else:
        status_key = 'ready_for_payout'
        status_label = 'Ready for payout'

    return {
        'file': transaction_file,
        'workflow': workflow,
        'billing_complete': bool(totals.get('complete')) and not billing_blockers,
        'billing_totals': totals,
        'billing_sides': side_rows,
        'saved_billing_commission_cents': int(saved_rep_commission),
        'saved_billing_gst_cents': int(saved_rep_gst),
        'saved_billing_total_cents': int(saved_rep_total),
        'outside_brokerage_commission_cents': int(outside_commission),
        'outside_brokerage_gst_cents': int(outside_gst),
        'outside_brokerage_total_cents': int(outside_total),
        'agents': agent_rows,
        'allocation_reconciled': allocation_ok and effective_complete,
        'effective_commission_cents': int(effective_commission) if effective_complete else None,
        'effective_actual_commission_cents': int(effective_commission) if effective_complete else None,
        'effective_gst_cents': int(effective_gst) if effective_complete else None,
        'effective_total_cents': int(effective_total) if effective_complete else None,
        'billing_difference_cents': billing_difference,
        'required_collection_cents': required_collection,
        'confirmed_collection_cents': int(confirmed_collection),
        'outstanding_collection_cents': int(outstanding),
        'overcollection_cents': int(overcollection),
        'previously_applied_cents': int(previously_applied),
        'eligible_transfer_cents': int(eligible_transfer_cents),
        'eligible_receipt_cents': int(eligible_receipt_cents),
        'eligible_receipts': [row for row in receipt_rows if row['eligible']],
        'eligible_transfers': [row for row in transfer_rows if row['eligible']],
        'transfer_rows': transfer_rows,
        'receipt_rows': receipt_rows,
        'eligible_collection_sources': eligible_sources,
        'required_collection_date': collection_date,
        'collection_prerequisites': collection_prereq,
        'prerequisite_status': collection_prereq.get('prerequisite_status', ''),
        'collection_summary': collection_prereq.get('commission_collection'),
        'collection_blockers': list(dict.fromkeys(collection_blockers)),
        'reconciliation_blockers': list(dict.fromkeys(reconciliation_blockers)),
        'blockers': all_blockers,
        'warnings': list(dict.fromkeys(warnings)),
        'payout_allowed': not all_blockers,
        'reconciliation_required': bool(
            billing_difference or overcollection or all_blockers
        ),
        'status_key': status_key,
        'status_label': status_label,
        'unresolved_invoice_count': len(unresolved_invoices),
        'unresolved_credit_count': len(unresolved_credits),
        'has_existing_payout': bool(existing_payouts),
        'has_cap_receipt': receipt_exists,
    }


def _collection_prerequisites(transaction_file, *, workflow, required_cents):
    """Delegate to the existing payout collection/trust prerequisite service."""
    from transactions.operations import payout_collection_prerequisites
    if required_cents is None:
        return payout_collection_prerequisites(transaction_file)
    return payout_collection_prerequisites(
        transaction_file, expected_cents=int(required_cents),
    )
