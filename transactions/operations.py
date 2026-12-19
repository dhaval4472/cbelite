"""Office workflows: assignments, allocations, waivers, conditions, payouts, completion."""
import hashlib
import json
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from core.money import apply_percentage, format_cad_cents, from_cents, round_money, to_cents
from core.models import AuditLog, BusinessConfig


def _require_admin(actor):
    if actor is None or getattr(actor, 'role', None) != 'admin':
        raise PermissionError('This action is restricted to an authorized office administrator.')
    return actor


# -- agent assignments ----------------------------------------------------

def sync_file_assignments(transaction_file, buyer_agents=None, seller_agents=None,
                          actor=None):
    """Persist FileAgentAssignment rows from explicit or legacy side agents.

    Passing explicit lists sets the exact assignments for that side; None
    derives the legacy primary side-agent mapping. Returns the assignment map.
    """
    from transactions.models import FileAgentAssignment
    from transactions.services import _legacy_side_agent_map, side_agents

    if buyer_agents is None or seller_agents is None:
        legacy = _legacy_side_agent_map(transaction_file)
        if buyer_agents is None:
            buyer_agents = [legacy.get('buyer')] if legacy.get('buyer') else []
        if seller_agents is None:
            seller_agents = [legacy.get('seller')] if legacy.get('seller') else []

    desired = set()
    for side_name, agents in (('buyer', buyer_agents), ('seller', seller_agents)):
        for agent in agents:
            if agent is not None:
                desired.add((agent.pk, side_name))
    existing = set(transaction_file.agent_assignments.values_list('agent_id', 'side'))
    if desired != existing:
        with transaction.atomic():
            transaction_file.agent_assignments.exclude(
                **{})  # evaluate below
            # Delete stale rows per side/agent; rows not in desired removed.
            for assignment in list(transaction_file.agent_assignments.all()):
                if (assignment.agent_id, assignment.side) not in desired:
                    assignment.delete()
            for agent_id, side_name in desired:
                FileAgentAssignment.objects.get_or_create(
                    file=transaction_file, agent_id=agent_id, side=side_name,
                    defaults={'created_by': actor},
                )
            if actor is not None:
                AuditLog.record(
                    actor, 'File agent assignments updated', 'TransactionFile',
                    transaction_file.pk,
                    f'{transaction_file.file_number}: assigned agents updated.',
                )
    return {
        'buyer': list(transaction_file.agent_assignments.filter(side='buyer').select_related('agent')),
        'seller': list(transaction_file.agent_assignments.filter(side='seller').select_related('agent')),
    }


# -- commission allocation for co-assigned agents -------------------------

def _side_commission_inputs(transaction_file, side_name):
    from billing.models import BillingSide
    side = BillingSide.objects.filter(file=transaction_file, side=side_name).first()
    if side is None or side.calculation_state != 'draft' or side.commission_amount_cents is None:
        return {'available_before_gst_cents': None, 'gst_cents': None,
                'total_cents': None, 'side': side}
    return {
        'available_before_gst_cents': side.commission_amount_cents or 0,
        'gst_cents': side.gst_cents or 0,
        'total_cents': side.total_cents or 0,
        'side': side,
    }


def _allocation_amount_cents(allocation, available_cents):
    if allocation.allocation_type == 'fixed':
        return allocation.fixed_amount_cents or 0
    if allocation.percentage is None or available_cents is None:
        return None
    return to_cents(round_money(
        from_cents(available_cents) * Decimal(allocation.percentage) / Decimal('100')
    ))


def agent_allocations_plan(transaction_file):
    """Preview per-side allocation rows and validation errors/warnings.

    Allocation rules are proposed/reviewable until the broker confirms how
    percentage/fixed allocations control final financial posting. Totals are
    validated against the saved BillingSide commission (pre-GST) and never
    duplicate the full side commission for every co-assigned agent.
    """
    from billing.services import represented_sides
    from transactions.models import FileAgentAllocation
    from transactions.services import side_agent_lists

    side_lists = side_agent_lists(transaction_file)
    represented = represented_sides(transaction_file)
    plan = {}
    all_errors = []
    all_warnings = []
    for side_name in ('buyer', 'seller'):
        if side_name not in represented:
            continue
        agents = side_lists.get(side_name, [])
        inputs = _side_commission_inputs(transaction_file, side_name)
        available = inputs['available_before_gst_cents']
        allocations = {
            item.agent_id: item for item in FileAgentAllocation.objects.filter(
                file=transaction_file, side=side_name,
            ).select_related('agent')
        }
        rows = []
        if len(agents) > 1 and not allocations:
            all_warnings.append(
                f'{side_name.title()} side has multiple agents but no explicit allocation rule. '
                'Record a percentage or fixed allocation before using these amounts for payout.'
            )
        total_allocated = 0
        missing = False
        for agent in agents:
            allocation = allocations.get(agent.pk)
            amount = _allocation_amount_cents(allocation, available) if allocation else None
            if len(agents) == 1 and allocation is None:
                amount = available
            if amount is None:
                missing = True
            else:
                total_allocated += amount
            rows.append({
                'agent': agent,
                'allocation': allocation,
                'allocation_type': allocation.get_allocation_type_display() if allocation else ('Full side (single agent)' if len(agents) == 1 else 'Not set'),
                'percentage': allocation.percentage if allocation else None,
                'fixed_amount_cents': allocation.fixed_amount_cents if allocation else None,
                'allocated_before_gst_cents': amount,
                'notes': allocation.notes if allocation else '',
            })
        side_errors = []
        if len(agents) > 1 and missing:
            side_errors.append(f'{side_name.title()} side needs an allocation for every assigned agent.')
        if available is not None and total_allocated > available:
            side_errors.append(
                f'{side_name.title()} side allocations exceed the saved side commission '
                f'({format_cad_cents(available)} before GST).'
            )
        elif len(agents) > 1 and available is not None and not missing \
                and total_allocated != available:
            side_errors.append(
                f'{side_name.title()} side allocations must total the saved side commission '
                f'({format_cad_cents(available)} before GST) before payout.'
            )
        if available is None and len(agents) > 1:
            side_errors.append(
                f'Save the {side_name} Billing side commission before recording allocations.'
            )
        plan[side_name] = {
            'side': side_name,
            'agents': agents,
            'available_before_gst_cents': available,
            'gst_cents': inputs['gst_cents'],
            'total_cents': inputs['total_cents'],
            'allocations': rows,
            'total_allocated_before_gst_cents': total_allocated,
            'errors': side_errors,
            'warnings': all_warnings if side_name == 'buyer' else [],
        }
        all_errors.extend(side_errors)
    return {
        'sides': plan,
        'errors': all_errors,
        'warnings': all_warnings,
        'valid': not all_errors and not all_warnings,
        'multi_agent_side': any(len(side_lists.get(s, [])) > 1 for s in represented),
    }


def save_agent_allocation(transaction_file, *, agent, side, allocation_type,
                          percentage=None, fixed_amount_cents=None, notes='', actor=None):
    from transactions.models import FileAgentAllocation
    from transactions.services import side_agent_lists

    _require_admin(actor)
    if side not in {'buyer', 'seller'}:
        raise ValueError('Choose a valid file side.')
    if allocation_type not in {'percentage', 'fixed'}:
        raise ValueError('Choose percentage or fixed allocation.')
    assigned_agents = side_agent_lists(transaction_file).get(side, [])
    if agent not in assigned_agents:
        raise ValueError('That agent is not assigned to this side of the file.')
    if transaction_file.agent_payouts.filter(kind='payout').exists():
        raise ValueError(
            'Payouts have already been posted for this file. Preserve historical allocations '
            'and use an audited payout correction instead.'
        )
    if allocation_type == 'percentage':
        if percentage is None or percentage < 0 or percentage > 100:
            raise ValueError('Enter a percentage between 0 and 100.')
        fixed_amount_cents = None
    else:
        if fixed_amount_cents is None or fixed_amount_cents < 0:
            raise ValueError('Enter a non-negative fixed amount.')
        percentage = None
    inputs = _side_commission_inputs(transaction_file, side)
    available = inputs['available_before_gst_cents']
    if available is None:
        raise ValueError('Save the Billing side commission before recording allocations.')
    existing = {
        row.agent_id: row for row in FileAgentAllocation.objects.filter(
            file=transaction_file, side=side,
        )
    }
    proposed = FileAgentAllocation(
        file=transaction_file, agent=agent, side=side,
        allocation_type=allocation_type, percentage=percentage,
        fixed_amount_cents=fixed_amount_cents, notes=(notes or '').strip(),
    )
    total = 0
    for assigned in assigned_agents:
        row = proposed if assigned.pk == agent.pk else existing.get(assigned.pk)
        amount = _allocation_amount_cents(row, available) if row else None
        if assigned.pk == agent.pk and amount is None:
            amount = 0
        if amount is not None:
            total += amount
    if total > available:
        raise ValueError(
            f'Allocations for this side cannot exceed the saved commission '
            f'({format_cad_cents(available)} before GST).'
        )
    with transaction.atomic():
        previous = existing.get(agent.pk)
        old_summary = ''
        if previous is not None:
            old_summary = (
                f'previous {previous.get_allocation_type_display()} '
                f'{previous.percentage if previous.allocation_type == "percentage" else previous.fixed_amount_cents}'
            )
        allocation, created = FileAgentAllocation.objects.update_or_create(
            file=transaction_file, agent=agent, side=side,
            defaults={
                'allocation_type': allocation_type,
                'percentage': percentage,
                'fixed_amount_cents': fixed_amount_cents,
                'notes': (notes or '').strip(),
                'created_by': actor,
            },
        )
        AuditLog.record(
            actor,
            'Agent allocation recorded' if created else 'Agent allocation updated',
            'FileAgentAllocation', allocation.pk,
            f'{transaction_file.file_number}: {side} side, {agent.full_name}, '
            f'{allocation.get_allocation_type_display()} '
            f'{allocation.percentage if allocation_type == "percentage" else format_cad_cents(allocation.fixed_amount_cents or 0)}'
            + (f' ({old_summary})' if old_summary else '')
            + '; proposed allocation only.',
        )
    return allocation


# -- split waiver ---------------------------------------------------------

def create_split_waiver(transaction_file, *, side, agent, reason, actor=None):
    from agents.models import CapContribution, FileCapPosting
    from transactions.models import SplitWaiver
    from transactions.services import side_agent_lists

    _require_admin(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for the split waiver.')
    if side not in {'buyer', 'seller'}:
        raise ValueError('Choose a valid file side.')
    if agent not in side_agent_lists(transaction_file).get(side, []):
        raise ValueError('That agent is not assigned to this side of the file.')
    if FileCapPosting.objects.filter(file=transaction_file, agent=agent).exists() or \
            CapContribution.objects.filter(transaction=transaction_file, agent=agent).exists():
        raise ValueError(
            'This side charge has already posted. Record an audited adjustment workflow '
            'instead of rewriting posted history.'
        )
    if transaction_file.agent_payouts.filter(kind='payout').exists():
        raise ValueError(
            'A payout has already been posted for this file; a split waiver cannot rewrite it.'
        )
    with transaction.atomic():
        waiver, created = SplitWaiver.objects.update_or_create(
            file=transaction_file, side=side, agent=agent,
            defaults={'reason': reason, 'created_by': actor, 'active': True},
        )
        AuditLog.record(
            actor, 'Split waiver recorded', 'SplitWaiver', waiver.pk,
            f'{transaction_file.file_number}: {side} side charge for {agent.full_name} '
            f'set to zero. Reason: {reason}. Plan and other files unchanged; '
            'GST/cap treatment requires brokerage confirmation.',
        )
    return waiver


def remove_split_waiver(waiver, actor=None):
    _require_admin(actor)
    waiver.active = False
    waiver.save(update_fields=['active'])
    AuditLog.record(
        actor, 'Split waiver removed', 'SplitWaiver', waiver.pk,
        f'{waiver.file.file_number}: {waiver.side} waiver for {waiver.agent.full_name} removed.',
    )
    return waiver


# -- payout push / corrections -------------------------------------------

def _agent_side_names_for(transaction_file, agent):
    from transactions.services import side_agent_lists

    lists = side_agent_lists(transaction_file)
    return [side for side in ('buyer', 'seller') if agent in lists.get(side, [])]


def _breakdown_for_amounts(agent, gross_before_cents, gst_cents, waived=False):
    """Deterministic existing-calculator preview for one agent share.

    Shows pre-GST/GST/total and the legacy office split/net calculation. It
    does not post anything; cap treatment stays separately displayed.
    """
    from agents.services import effective_cap_accumulated
    total_cents = gross_before_cents + gst_cents
    if waived:
        office_split = 0
        cap_status = 'waived'
    elif agent.plan == 'fixed':
        office_split = min(agent.fixed_fee_cents, total_cents) if total_cents else 0
        cap_status = 'fixed'
    else:
        charge = to_cents(apply_percentage(from_cents(total_cents), agent.split_percentage))
        room = max(0, agent.annual_cap_cents - effective_cap_accumulated(agent))
        if agent.annual_cap_cents and room <= 0:
            office_split = min(agent.fee_after_cap_cents, total_cents) if total_cents else 0
            cap_status = 'after_cap'
        elif charge <= room:
            office_split = charge
            cap_status = 'before_cap'
        else:
            office_split = min(room + agent.fee_after_cap_cents, total_cents) if total_cents else 0
            cap_status = 'crossing'
    return office_split, max(0, total_cents - office_split), cap_status


def payout_collection_prerequisites(transaction_file, expected_cents=None):
    """Collection/transfer prerequisites before an agent payout Push.

    Agent money always comes from brokerage chequing, never directly from trust.
    The applicable commission must first be collected into the brokerage's
    chequing/trust workflow. Returns blockers and the earliest date on which an
    agent payout may be recorded.
    """
    from billing.services import billing_sides_summary, billing_totals_summary
    from transactions.models import TrustPayout
    from transactions.services import (
        WORKFLOW_BUYER_NEW_HOME, WORKFLOW_BUYER_RESALE,
        WORKFLOW_BUYER_SHAY_RESTRICTED, WORKFLOW_DUAL_RESALE,
        WORKFLOW_SELLER_RESALE, WORKFLOW_SHAY_DUAL, WORKFLOW_SHAY_SELLER,
        buyer_commission_collection_summary, commission_payout_summary,
        transaction_workflow,
    )

    workflow = transaction_workflow(transaction_file)
    if expected_cents is None:
        totals = billing_totals_summary(transaction_file, billing_sides_summary(transaction_file))
        expected_cents = totals.get('total_cents') or 0
    blockers = []
    required_date = None
    prerequisite_status = 'Not applicable'
    commission_collection = None
    from transactions.trust_workflow import financial_shortfall_state
    trust_financial_state = financial_shortfall_state(transaction_file)
    if trust_financial_state['on_hold'] or trust_financial_state['shortfall_cents'] > 0:
        blockers.append(
            'Resolve the trust financial hold or shortfall and complete the '
            'documented review before recording an agent payout.'
        )
        prerequisite_status = 'Trust financial hold active'

    if workflow == WORKFLOW_BUYER_RESALE:
        collection_summary = buyer_commission_collection_summary(
            transaction_file, expected_cents=expected_cents,
        )
        commission_collection = collection_summary
        required_date = collection_summary['collection_date']
        if expected_cents > 0 and not collection_summary['has_eligible_receipt']:
            blockers.append(
                'Record the buyer-side commission received into brokerage chequing '
                'before recording the agent payout.'
            )
            prerequisite_status = 'Commission collection outstanding'
        elif collection_summary['outstanding_cents'] > 0:
            blockers.append(
                'Buyer commission collected into chequing is less than the expected '
                'commission. Record the remaining office collection before agent payout.'
            )
            prerequisite_status = 'Commission collection incomplete'
        else:
            prerequisite_status = 'Commission collected into chequing'

    elif workflow in {
        WORKFLOW_BUYER_NEW_HOME, WORKFLOW_SELLER_RESALE, WORKFLOW_DUAL_RESALE,
        WORKFLOW_SHAY_SELLER, WORKFLOW_SHAY_DUAL,
    }:
        summary = commission_payout_summary(transaction_file)
        transfers = [
            payout for payout in TrustPayout.objects.filter(
                file=transaction_file,
                payment_type='brokerage_account',
                date_paid__isnull=False,
                amount_cents__isnull=False,
            ).exclude(amount_cents=0).order_by('date_paid', 'pk')
            if not payout.has_reversal
        ]
        if transfers:
            required_date = max(payout.date_paid for payout in transfers)
        if not summary['complete']:
            prerequisite_status = 'Billing calculation incomplete'
        elif not summary['started']:
            blockers.append(
                'Complete the trust commission settlement and transfer the brokerage '
                'commission to chequing before recording an agent payout.'
            )
            prerequisite_status = 'Trust commission settlement not started'
        elif summary['stale_reason']:
            blockers.append(
                'The commission settlement is flagged for review. Recalculate it and '
                'resolve the changed figures before recording an agent payout.'
            )
            prerequisite_status = 'Commission settlement review required'
        elif summary['outside_remaining_cents'] > 0:
            blockers.append(
                'Pay the required outside brokerage share in full before transferring '
                'the brokerage commission and recording an agent payout.'
            )
            prerequisite_status = 'Outside brokerage payment outstanding'
        elif not transfers:
            blockers.append(
                'Record the transfer of the brokerage commission from trust to '
                'brokerage chequing before recording an agent payout.'
            )
            prerequisite_status = 'Brokerage commission transfer required'
        elif summary['current_cents'] > 0 or summary['workflow'] != 'completed':
            blockers.append(
                'Transfer the remaining commission trust balance to brokerage '
                'chequing before recording an agent payout.'
            )
            prerequisite_status = 'Trust-to-chequing transfer incomplete'
        else:
            required_transfer_cents = max(
                0,
                (summary['expected_cents'] or 0)
                - (summary['outside_required_cents'] or 0),
            )
            transfer_total_cents = sum(
                abs(payout.amount_cents or 0) for payout in transfers
            )
            if required_transfer_cents > 0 and transfer_total_cents < required_transfer_cents:
                blockers.append(
                    'The recorded trust-to-chequing commission transfer is less '
                    'than the required brokerage commission. Record the full '
                    'transfer before recording an agent payout.'
                )
                prerequisite_status = 'Brokerage commission transfer incomplete'
            else:
                prerequisite_status = 'Commission transferred to chequing'

    elif workflow == WORKFLOW_BUYER_SHAY_RESTRICTED:
        blockers.append('Buyer-only Shay Homes files are restricted and do not support agent payout pushes.')
        prerequisite_status = 'Restricted workflow'
    else:
        blockers.append('This transaction workflow does not support an agent payout push.')
        prerequisite_status = 'Unsupported workflow'

    return {
        'workflow': workflow,
        'blockers': blockers,
        'required_collection_date': required_date,
        'prerequisite_status': prerequisite_status,
        'commission_collection': commission_collection,
    }


def _cap_json_safe(value):
    from datetime import date, datetime
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _cap_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cap_json_safe(v) for v in value]
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    return str(value)


def _cap_spec_settlement_row(transaction_file, agent):
    """Build one authoritative cap-settlement row (forecast until Push)."""
    from agents.cap_engine import (
        build_payout_settlement_plan, simulate_obligations_for_payout,
    )
    from billing.services import monthly_due_deduction_for

    plan = build_payout_settlement_plan(transaction_file, agent)
    share = plan['share']
    blockers = list(plan['blockers'])
    warnings = list(plan['warnings'])
    target_row = plan.get('target_row')
    adjustment = plan.get('adjustment')
    period = plan.get('period')
    gross = plan.get('effective_gross_commission_cents')
    gst = plan.get('effective_gst_cents')
    total = plan.get('effective_total_commission_cents')
    gross = 0 if gross is None else int(gross)
    gst = 0 if gst is None else int(gst)
    total = 0 if total is None else int(total)
    if not share.get('complete'):
        gross = 0
        gst = 0
        total = 0
    cap_ded_pre = cap_ded_gst = cap_ded_total = 0
    invoice_pre = invoice_gst = invoice_total = 0
    credit_pre = credit_gst = credit_total = 0
    base_net = 0
    lines = []
    if adjustment and share.get('complete') and not blockers:
        lines = adjustment['lines']
        cap_ded_pre = int(adjustment['deduction_cents'] or 0)
        cap_ded_gst = int(adjustment['deduction_gst_cents'] or 0)
        cap_ded_total = int(adjustment['deduction_with_gst_cents'] or 0)
        if cap_ded_pre > gross:
            # Collect all available commission; invoice only the remainder.
            invoice_pre = cap_ded_pre - gross
            invoice_total = max(0, cap_ded_total - total)
            invoice_gst = max(0, invoice_total - invoice_pre)
            base_net = 0
        else:
            base_net = total - cap_ded_total
            if base_net < 0:
                invoice_total = -base_net
                invoice_pre = 0
                invoice_gst = invoice_total
                base_net = 0
        if cap_ded_pre < 0:
            credit_pre = -cap_ded_pre
            credit_gst = max(0, -cap_ded_gst)
            credit_total = max(0, -cap_ded_total)
    deduction = monthly_due_deduction_for(transaction_file, agent)
    dues_requested = int(deduction.amount_cents) if deduction else 0
    available_for_dues = max(0, base_net)
    if dues_requested > available_for_dues:
        blockers.append(
            f'{agent.full_name}: monthly due deduction of '
            f'{format_cad_cents(dues_requested)} exceeds commission available '
            f'after the cap settlement ({format_cad_cents(available_for_dues)}). '
            'Review the deduction priority before payout; no balance is discarded.'
        )
        dues_applied = available_for_dues
        dues_shortfall = dues_requested - dues_applied
    else:
        dues_applied = dues_requested
        dues_shortfall = 0
    net_before_obligations = available_for_dues - dues_applied
    obligation_plan = simulate_obligations_for_payout(
        agent, net_before_obligations,
    )
    net_payout = max(0, net_before_obligations + obligation_plan['net_adjustment_cents'])
    if target_row:
        if target_row['collapsed']:
            cap_status = 'collapsed'
        elif target_row['remaining_before_cents'] <= 0 and target_row['toward_cap_cents'] == 0:
            cap_status = 'after_cap'
        elif (
            target_row['remaining_before_cents'] > 0
            and target_row['remaining_after_cents'] == 0
        ):
            cap_status = 'at_cap'
        elif target_row['toward_cap_cents'] < target_row['normal_cents']:
            cap_status = 'crossing'
        else:
            cap_status = 'before_cap'
    else:
        cap_status = 'blocked'
    posted = bool(plan.get('posted'))
    existing_payouts = list(transaction_file.agent_payouts.filter(
        agent=agent, kind='payout',
    ))
    has_posted_payout = bool(existing_payouts)
    posted_amount = sum(
        payout.net_payout_cents for payout in transaction_file.agent_payouts.filter(
            agent=agent,
        )
    )
    side_names = share.get('sides', [])
    side_value = side_names[0] if len(side_names) == 1 else ''
    sides_label = ' + '.join(
        name.title() for name in side_names
    ) or '—'
    existing_applications = []
    for app in obligation_plan.get('applications', []):
        obligation = app['obligation']
        existing_applications.append({
            'obligation_id': obligation.pk,
            'direction': obligation.direction,
            'amount_cents': app['amount_cents'],
            'origin_file_number': obligation.origin_file.file_number,
            'cap_period_start': obligation.cap_period_start,
            'due_date': obligation.due_date,
            'reason': obligation.reason,
        })
    classification = (
        'Posted payout' if has_posted_payout
        else ('Forecast only — not posted' if not blockers else 'Blocked — resolution required')
    )
    cap_settlement = {
        'period': period,
        'period_start': plan.get('period_start'),
        'period_end': plan.get('period_end'),
        'period_snapshot': plan.get('period_snapshot') or {},
        'cap_date': plan.get('cap_date'),
        'cap_date_source': plan.get('cap_date_source') or '',
        'qualifying_date': plan.get('cap_date'),
        'expected_commission_cents': share.get('gross_before_gst_cents'),
        'actual_commission_cents': (
            plan.get('override').actual_commission_cents
            if plan.get('override') is not None else None
        ),
        'commission_source': target_row.get('commission_source') if target_row else 'missing',
        'normal_cents': target_row.get('normal_cents') if target_row else None,
        'target_cents': target_row.get('target_cents') if target_row else None,
        'target_gst_cents': target_row.get('gst_cents') if target_row else None,
        'toward_cap_cents': target_row.get('toward_cap_cents') if target_row else None,
        'remaining_before_cents': (
            target_row.get('remaining_before_cents') if target_row else None
        ),
        'remaining_after_cents': (
            target_row.get('remaining_after_cents') if target_row else None
        ),
        'already_charged_cents': (
            int((plan.get('ledger_row') or {}).get('amount_cents') or 0)
        ),
        'already_charged_gst_cents': (
            int((plan.get('ledger_row') or {}).get('gst_cents') or 0)
        ),
        'deduction_before_gst_cents': cap_ded_pre,
        'deduction_gst_cents': cap_ded_gst,
        'deduction_with_gst_cents': cap_ded_total,
        'invoice_before_gst_cents': invoice_pre,
        'invoice_gst_cents': invoice_gst,
        'invoice_total_cents': invoice_total,
        'credit_before_gst_cents': credit_pre,
        'credit_gst_cents': credit_gst,
        'credit_total_cents': credit_total,
        'dues_requested_cents': dues_requested,
        'dues_applied_cents': dues_applied,
        'dues_shortfall_cents': dues_shortfall,
        'dues_comment': deduction.comment if deduction else '',
        'net_before_obligations_cents': net_before_obligations,
        'obligation_plan': obligation_plan,
        'obligation_applications': existing_applications,
        'net_payout_cents': net_payout,
        'lines': lines,
        'adjustment': adjustment,
        'targets': plan.get('targets') or [],
        'posted': posted,
        'classification': classification,
        'plan_snapshot': plan.get('period_snapshot') or {},
        'blockers': blockers,
        'warnings': warnings,
    }
    return {
        'agent': agent,
        'side': side_value,
        'sides_label': sides_label,
        'sides': side_names,
        'gross_before_gst_cents': gross,
        'gst_cents': gst,
        'gross_including_gst_cents': total,
        'office_split_cents': cap_ded_total,
        'other_deductions_cents': dues_applied,
        'net_payout_cents': net_payout,
        'cap_status': cap_status,
        'cap_deduction_before_gst_cents': cap_ded_pre,
        'cap_deduction_gst_cents': cap_ded_gst,
        'cap_deduction_with_gst_cents': cap_ded_total,
        'invoice_before_gst_cents': invoice_pre,
        'invoice_gst_cents': invoice_gst,
        'invoice_total_cents': invoice_total,
        'credit_before_gst_cents': credit_pre,
        'credit_gst_cents': credit_gst,
        'credit_total_cents': credit_total,
        'waived': bool(share.get('waived_sides')),
        'allocation_note': (
            'Explicit allocation applied' if share.get('complete')
            and share.get('allocation_pending') is False else ''
        ),
        'posted_payout_cents': posted_amount,
        'has_posted_payout': has_posted_payout,
        'classification': classification,
        'cap_settlement': cap_settlement,
        'blockers': blockers,
        'warnings': warnings,
    }


def _cap_preview_token(preview):
    payload = {
        'file': preview['file'].pk if preview.get('file') is not None else None,
        'blockers': preview.get('blockers', []),
        'required_collection_date': (
            preview.get('required_collection_date').isoformat()
            if preview.get('required_collection_date') else ''
        ),
        'rows': [],
    }
    for row in preview.get('rows', []):
        cap = row.get('cap_settlement', {})
        payload['rows'].append({
            'agent': row['agent'].pk,
            'gross': row['gross_before_gst_cents'],
            'gst': row['gst_cents'],
            'total': row['gross_including_gst_cents'],
            'cap_ded_pre': cap.get('deduction_before_gst_cents'),
            'cap_ded_gst': cap.get('deduction_gst_cents'),
            'cap_ded_total': cap.get('deduction_with_gst_cents'),
            'target': cap.get('target_cents'),
            'target_gst': cap.get('target_gst_cents'),
            'toward': cap.get('toward_cap_cents'),
            'remaining_after': cap.get('remaining_after_cents'),
            'invoice': cap.get('invoice_total_cents'),
            'credit': cap.get('credit_total_cents'),
            'dues': cap.get('dues_applied_cents'),
            'obligations': [
                [item['obligation_id'], item['amount_cents']]
                for item in cap.get('obligation_applications', [])
            ],
            'net': row['net_payout_cents'],
            'period': (
                cap.get('period').pk
                if hasattr(cap.get('period'), 'pk')
                else (
                    cap.get('period_start').isoformat()
                    if cap.get('period_start') else None
                )
            ),
            'plan_snapshot': cap.get('plan_snapshot', {}),
            'lines': [
                {
                    'key': str(line.get('key')),
                    'kind': line.get('kind'),
                    'amount': line.get('amount_cents'),
                    'gst': line.get('gst_cents'),
                    'target': line.get('target_cents'),
                    'target_gst': line.get('target_gst_cents'),
                    'already': line.get('already_charged_cents'),
                    'already_gst': line.get('already_charged_gst_cents'),
                }
                for line in cap.get('lines', [])
            ],
        })
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _cap_spec_payout_push_preview(transaction_file):
    from agents.models import CapPayoutReceipt
    from billing.services import (
        billing_sides_summary, billing_totals_summary,
    )
    from transactions.services import side_agent_lists

    sides_summary = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides_summary)
    plan = agent_allocations_plan(transaction_file)
    represented = {
        side for side in ('buyer', 'seller')
        if any(
            entry.get('represented')
            for name, entry in sides_summary.items() if name == side
        )
    }
    blockers = []
    if transaction_file.review_status != 'approved':
        blockers.append('File review must be approved before recording a payout.')
    if transaction_file.status not in {'active', 'sold'}:
        blockers.append('Finalize the file for billing before recording a payout.')
    if transaction_file.status in {'void', 'cancelled'}:
        blockers.append('Voided or cancelled files cannot receive a payout push.')
    if not totals['complete']:
        blockers.append('Complete both Billing sides before recording a payout.')
    if plan['multi_agent_side'] and plan['warnings']:
        blockers.extend(plan['warnings'])
    if plan['errors']:
        blockers.extend(plan['errors'])
    config = BusinessConfig.get_singleton()
    if not config.finalisation_available:
        blockers.append(
            'Financial posting is disabled or business policies are not configured. '
            'Confirm posting controls before recording a payout.'
        )
    collection = payout_collection_prerequisites(
        transaction_file, expected_cents=totals.get('total_cents') or 0,
    )
    blockers.extend(collection['blockers'])
    side_lists = side_agent_lists(transaction_file)
    seen_agents = []
    for side_name in ('buyer', 'seller'):
        for agent in side_lists.get(side_name, []):
            if agent is not None and agent.pk not in {a.pk for a in seen_agents}:
                seen_agents.append(agent)
    rows = []
    for agent in sorted(seen_agents, key=lambda item: item.pk):
        row = _cap_spec_settlement_row(transaction_file, agent)
        rows.append(row)
        for blocker in row.get('blockers', []):
            if blocker not in blockers:
                blockers.append(blocker)
    existing_payouts = list(transaction_file.agent_payouts.select_related(
        'agent',
    ).order_by('payout_date', 'pk'))
    existing_receipts = list(CapPayoutReceipt.objects.filter(
        file=transaction_file,
    ).select_related('payout', 'agent').order_by('pk'))
    preview = {
        'file': transaction_file,
        'billing_totals': totals,
        'rows': rows,
        'blockers': list(dict.fromkeys(blockers)),
        'can_push': not blockers and bool(rows),
        'existing_payouts': existing_payouts,
        'receipts': existing_receipts,
        'allocation_plan': plan,
        'collection_prerequisites': collection,
        'required_collection_date': collection['required_collection_date'],
        'prerequisite_status': collection['prerequisite_status'],
        'cap_spec_mode': True,
    }
    preview['preview_token'] = _cap_preview_token(preview)
    return preview


def payout_push_preview(transaction_file):
    """Preview payout breakdown for every represented agent before Push.

    In activated cap-spec mode this uses the canonical engine rows; otherwise
    the established legacy calculator remains untouched.
    """
    from agents.cap_engine import cap_spec_enabled
    if cap_spec_enabled():
        return _cap_spec_payout_push_preview(transaction_file)
    return _legacy_payout_push_preview(transaction_file)


def _legacy_payout_push_preview(transaction_file):
    """Legacy preview payout breakdown for every represented agent before Push."""
    from billing.services import (
        billing_sides_summary, billing_totals_summary, office_breakdowns,
        represented_sides,
    )
    from transactions.models import FileAgentAllocation, SplitWaiver
    from transactions.services import side_agent_lists

    sides_summary = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides_summary)
    plan = agent_allocations_plan(transaction_file)
    side_lists = side_agent_lists(transaction_file)
    represented = represented_sides(transaction_file)
    waivers = set(SplitWaiver.objects.filter(
        file=transaction_file, active=True,
    ).values_list('side', 'agent_id'))
    existing_payouts = list(transaction_file.agent_payouts.select_related('agent').order_by('payout_date', 'pk'))

    rows = []
    blockers = []
    if not transaction_file.review_status == 'approved':
        blockers.append('File review must be approved before recording a payout.')
    if transaction_file.status not in {'active', 'sold'}:
        blockers.append('Finalize the file for billing before recording a payout.')
    if transaction_file.status in {'void', 'cancelled'}:
        blockers.append('Voided or cancelled files cannot receive a payout push.')
    if not totals['complete']:
        blockers.append('Complete both Billing sides before recording a payout.')
    if plan['multi_agent_side'] and plan['warnings']:
        blockers.extend(plan['warnings'])
    if plan['errors']:
        blockers.extend(plan['errors'])
    collection = payout_collection_prerequisites(
        transaction_file, expected_cents=totals.get('total_cents') or 0,
    )
    blockers.extend(collection['blockers'])

    # Build per-agent shares. When a side has explicit allocations for multiple
    # agents, use the proposed allocation shares; otherwise use legacy primary
    # agent breakdowns. No full side is duplicated across co-agents.
    allocated_rows_by_side = {}
    for side_name in ('buyer', 'seller'):
        if side_name not in represented:
            continue
        side_inputs = _side_commission_inputs(transaction_file, side_name)
        available = side_inputs['available_before_gst_cents']
        allocations = {
            item.agent_id: item for item in FileAgentAllocation.objects.filter(
                file=transaction_file, side=side_name,
            )
        }
        agents = side_lists.get(side_name, [])
        if available is not None and available > 0 and allocations and len(agents) > 1:
            rows_for_side = []
            remaining_gst = side_inputs['gst_cents'] or 0
            shares = []
            for idx, agent in enumerate(agents):
                allocation = allocations.get(agent.pk)
                if allocation is None:
                    continue
                amount = _allocation_amount_cents(allocation, available)
                if amount is None:
                    continue
                shares.append((agent, amount, allocation))
            total_share_pre = sum(item[1] for item in shares) or 1
            for idx, (agent, amount, allocation) in enumerate(shares):
                if idx == len(shares) - 1:
                    gst_share = remaining_gst
                else:
                    gst_share = to_cents(round_money(
                        from_cents(side_inputs['gst_cents'] or 0) * Decimal(amount) / Decimal(total_share_pre)
                    ))
                    remaining_gst -= gst_share
                rows_for_side.append({
                    'agent': agent,
                    'side': side_name,
                    'sides_label': side_name.title(),
                    'gross_before_gst_cents': amount,
                    'gst_cents': gst_share,
                    'gross_including_gst_cents': amount + gst_share,
                    'allocation_note': f'Allocation: {allocation.get_allocation_type_display()}'
                    if allocation else 'Allocation required',
                })
            allocated_rows_by_side[side_name] = rows_for_side

    # Build single/primary agent rows from existing BillingSide values.
    existing_primary_by_agent = {}
    for breakdown in office_breakdowns(transaction_file):
        agent = breakdown['agent']
        agent_side_names = _agent_side_names_for(transaction_file, agent)
        if any(side_name in allocated_rows_by_side for side_name in agent_side_names):
            continue
        gross_before = 0
        gst_total = 0
        total_total = 0
        side_names = [name for name in agent_side_names if name in represented]
        for name in side_names:
            side_data = sides_summary.get(name, {})
            values = side_data.get('values', {})
            if values.get('state') == 'draft':
                gross_before += values.get('commission_cents') or 0
                gst_total += values.get('gst_cents') or 0
                total_total += values.get('total_cents') or 0
        waived = bool(side_names) and all((name, agent.pk) in waivers for name in side_names)
        office_split, net_after_split, cap_status = _breakdown_for_amounts(
            agent, gross_before, gst_total, waived=waived,
        )
        # Keep legacy agent-specific monthly-due deduction visible separately.
        deductions = breakdown.get('deduction_cents', 0)
        net_payout = max(0, net_after_split - deductions)
        existing_primary_by_agent[agent.pk] = {
            'agent': agent,
            'side': side_names[0] if len(side_names) == 1 else '',
            'sides_label': ' + '.join(name.title() for name in side_names) or '—',
            'gross_before_gst_cents': gross_before,
            'gst_cents': gst_total,
            'gross_including_gst_cents': total_total,
            'office_split_cents': office_split,
            'other_deductions_cents': deductions,
            'net_payout_cents': net_payout,
            'cap_status': cap_status,
            'waived': waived,
            'allocation_note': 'Split waiver applied — GST/cap treatment pending confirmation' if waived else '',
        }
    # Convert allocation side rows to full payout row shape.
    co_rows = []
    for side_name, side_rows in allocated_rows_by_side.items():
        for item in side_rows:
            agent = item['agent']
            side_waived = (side_name, agent.pk) in waivers
            office_split, net_after_split, cap_status = _breakdown_for_amounts(
                agent, item['gross_before_gst_cents'], item['gst_cents'],
                waived=side_waived,
            )
            co_rows.append({
                **item,
                'office_split_cents': office_split,
                'other_deductions_cents': 0,
                'net_payout_cents': net_after_split,
                'cap_status': cap_status,
                'waived': side_waived,
            })
    rows = list(existing_primary_by_agent.values()) + co_rows
    # Combined dual-same agent row updated if allocated side rows exist: avoid
    # duplicate agent rows when same agent is allocated on both sides.
    merged = {}
    for row in rows:
        key = row['agent'].pk
        if key not in merged:
            merged[key] = row
            continue
        existing_row = merged[key]
        if existing_row.get('sides_label') == row.get('sides_label'):
            pass
        if existing_row.get('side') in {'buyer', 'seller'} and row.get('side') in {'buyer', 'seller'} and existing_row['side'] != row['side']:
            existing_row['side'] = ''
            existing_row['sides_label'] = f"{existing_row['sides_label'].split(' + ')[0]} + {row['sides_label']}"
        existing_row['gross_before_gst_cents'] += row['gross_before_gst_cents']
        existing_row['gst_cents'] += row['gst_cents']
        existing_row['gross_including_gst_cents'] += row['gross_including_gst_cents']
        existing_row['office_split_cents'] = existing_row.get('office_split_cents', 0) + row.get('office_split_cents', 0)
        existing_row['other_deductions_cents'] = existing_row.get('other_deductions_cents', 0) + row.get('other_deductions_cents', 0)
        existing_row['net_payout_cents'] = existing_row.get('net_payout_cents', 0) + row.get('net_payout_cents', 0)
    rows = list(merged.values())
    for row in rows:
        posted = [
            payout for payout in existing_payouts
            if payout.agent_id == row['agent'].pk
        ]
        row['posted_payout_cents'] = sum(
            payout.net_payout_cents for payout in posted
            if payout.kind in {'payout', 'adjustment'}
        )
        row['has_posted_payout'] = any(p.kind == 'payout' for p in posted)
    return {
        'file': transaction_file,
        'billing_totals': totals,
        'rows': rows,
        'blockers': blockers,
        'can_push': not blockers and bool(rows),
        'existing_payouts': existing_payouts,
        'allocation_plan': plan,
        'collection_prerequisites': collection,
        'required_collection_date': collection['required_collection_date'],
        'prerequisite_status': collection['prerequisite_status'],
    }


def _existing_payout_result(transaction_file, payouts, *, preview=None):
    from agents.models import CapPayoutReceipt
    receipts = list(CapPayoutReceipt.objects.filter(
        payout__in=payouts,
    ).select_related('payout', 'agent').order_by('pk'))
    if preview is None:
        preview = {
            'file': transaction_file,
            'rows': [],
            'blockers': [],
            'can_push': False,
            'existing_payouts': payouts,
            'receipts': receipts,
            'cap_spec_mode': True,
        }
    return {
        'already_posted': True,
        'rows': payouts,
        'receipts': receipts,
        'preview': preview,
    }


def _push_file_payout_cap_spec(transaction_file, *, actor, payout_date,
                               payment_method, reference, notes, confirmed,
                               preview_token=None):
    """Atomic cap-spec payout Push: payout + ledger + obligations + receipt."""
    from agents.cap_engine import (
        CapPlanPeriod, create_cap_obligation, post_cap_plan_entries,
        record_cap_obligation_settlement,
    )
    from agents.models import CapPayoutReceipt
    from transactions.models import AgentPayout

    _require_admin(actor)
    if not confirmed:
        raise ValueError('Confirm the payout details before recording the push.')
    if payout_date is None:
        raise ValueError('Enter the actual payout date.')
    if payout_date > timezone.localdate():
        raise ValueError('The payout date cannot be in the future.')
    config = BusinessConfig.get_singleton()
    if not config.finalisation_available:
        raise ValueError(
            'Financial posting is disabled or business policies are not configured.'
        )
    key_base = f'payout-push:{transaction_file.pk}:{payout_date.isoformat()}'
    existing = list(
        transaction_file.agent_payouts.filter(kind='payout').select_related('agent')
        .order_by('payout_date', 'agent_id')
    )
    if existing:
        matching = [
            payout for payout in existing
            if payout.idempotency_key.startswith(key_base + ':')
        ]
        if matching and len(matching) == len(existing):
            return _existing_payout_result(transaction_file, matching)
        raise ValueError(
            'A payout has already been pushed for this file on another date. '
            'Use an audited payout correction/adjustment instead of rewriting it.'
        )
    from transactions.models import TransactionFile
    with transaction.atomic():
        # SQLite serializes writes through this first UPDATE; PostgreSQL also
        # locks the file row for the outer transaction.
        TransactionFile.objects.filter(pk=transaction_file.pk).update(
            updated_at=timezone.now(),
        )
        transaction_file.refresh_from_db()
        existing = list(
            transaction_file.agent_payouts.filter(kind='payout')
            .select_related('agent').order_by('payout_date', 'agent_id')
        )
        if existing:
            matching = [
                payout for payout in existing
                if payout.idempotency_key.startswith(key_base + ':')
            ]
            if matching and len(matching) == len(existing):
                return _existing_payout_result(transaction_file, matching)
            raise ValueError(
                'A payout has already been pushed for this file on another date.'
            )
        preview_initial = payout_push_preview(transaction_file)
        if preview_initial['blockers']:
            raise ValueError(' '.join(preview_initial['blockers']))
        if not preview_initial['rows']:
            raise ValueError('There is no agent payout breakdown to record.')
        # Deterministic locks across all affected agent/period scopes.
        agent_ids = sorted({row['agent'].pk for row in preview_initial['rows']})
        from agents.models import CapObligation
        # Acquire agent-period locks first in deterministic order, then payout
        # obligations, so two files for the same agent cannot race a settlement.
        if agent_ids:
            list(CapPlanPeriod.objects.select_for_update().filter(
                agent_id__in=agent_ids,
            ).order_by('pk'))
            list(CapObligation.objects.select_for_update().filter(
                agent_id__in=agent_ids,
            ).order_by('agent_id', 'pk'))
        # Re-read every authoritative input after serialization.
        preview = payout_push_preview(transaction_file)
        if preview['blockers']:
            raise ValueError(' '.join(preview['blockers']))
        if preview_token and preview_token != preview['preview_token']:
            raise ValueError(
                'The payout figures or prerequisites changed after the preview. '
                'Review the updated preview before confirming.'
            )
        required_date = preview.get('required_collection_date')
        if required_date is not None and payout_date < required_date:
            raise ValueError(
                'The agent payout date cannot be earlier than the applicable '
                'commission collection or trust-to-chequing transfer date '
                f'({required_date.isoformat()}).'
            )
        rows = sorted(preview['rows'], key=lambda row: row['agent'].pk)
        created_payouts = []
        created_receipts = []
        for row in rows:
            agent = row['agent']
            cap = row['cap_settlement']
            period = cap.get('period')
            payout_reference = f'payout-push:{transaction_file.pk}:{payout_date.isoformat()}:{agent.pk}'
            payout = AgentPayout.objects.create(
                file=transaction_file,
                agent=agent,
                kind='payout',
                side=row.get('side', ''),
                gross_commission_cents=row['gross_before_gst_cents'],
                gst_cents=row['gst_cents'],
                total_commission_cents=row['gross_including_gst_cents'],
                office_split_cents=row['office_split_cents'],
                other_deductions_cents=row['other_deductions_cents'],
                net_payout_cents=row['net_payout_cents'],
                payout_date=payout_date,
                payment_method=payment_method or 'e_transfer',
                reference=(reference or '').strip(),
                notes=(notes or '').strip(),
                idempotency_key=f'{key_base}:{agent.pk}',
                created_by=actor,
            )
            created_payouts.append(payout)
            # 1) Append the cap ledger lines and link them to this payout.
            ledger_result = post_cap_plan_entries(
                agent, period, cap.get('targets') or [], transaction_file.pk,
                payout_reference,
                payout_commission_cents=row['gross_before_gst_cents'],
                actor=actor, lines=cap.get('lines') or [],
                settling_payout=payout, settlement_type='payout',
            )
            # 2) Create the invoice/credit record immediately for any residual.
            invoice_obligation = None
            credit_obligation = None
            if cap['invoice_total_cents'] > 0:
                invoice_obligation, _ = create_cap_obligation(
                    agent,
                    origin_file=transaction_file,
                    cap_period_start=cap['period_start'],
                    cap_period_end=cap['period_end'],
                    direction='receivable',
                    principal_cents=cap['invoice_before_gst_cents'],
                    gst_cents=cap['invoice_gst_cents'],
                    origin_date=payout_date,
                    reason=f'Commission cap payout shortfall — {transaction_file.file_number}',
                    reference=payout_reference,
                    idempotency_key=f'cap-obligation-payout:{transaction_file.pk}:{agent.pk}:{payout_date.isoformat()}',
                    origin_payout=payout,
                    actor=actor,
                )
            if cap['credit_total_cents'] > 0:
                credit_obligation, _ = create_cap_obligation(
                    agent,
                    origin_file=transaction_file,
                    cap_period_start=cap['period_start'],
                    cap_period_end=cap['period_end'],
                    direction='payable',
                    principal_cents=cap['credit_before_gst_cents'],
                    gst_cents=cap['credit_gst_cents'],
                    origin_date=payout_date,
                    reason=f'Commission cap payout credit — {transaction_file.file_number}',
                    reference=payout_reference,
                    idempotency_key=f'cap-obligation-credit:{transaction_file.pk}:{agent.pk}:{payout_date.isoformat()}',
                    origin_payout=payout,
                    actor=actor,
                )
                record_cap_obligation_settlement(
                    credit_obligation, credit_obligation.total_cents, payout_date,
                    method='payout_offset', reference=payout_reference,
                    note='Credit applied on this payout', payout=payout,
                    actor=actor,
                    idempotency_key=f'cap-credit-settle:{payout.pk}:{credit_obligation.pk}',
                )
            # 3) Apply open invoices/credits when the optional policy is on.
            for app in cap.get('obligation_plan', {}).get('applications', []):
                obligation = app['obligation']
                record_cap_obligation_settlement(
                    obligation, app['amount_cents'], payout_date,
                    method='payout_offset', reference=payout_reference,
                    note='Applied on next payout',
                    payout=payout, actor=actor,
                    idempotency_key=f'cap-obligation-apply:{payout.pk}:{obligation.pk}',
                )
            receipt_data = {
                'preview_token': preview.get('preview_token', ''),
                'payout_reference': payout_reference,
                'created_by': actor.username if actor is not None else '',
                'cap_date': cap.get('period_snapshot', {}),
                'period_snapshot': cap.get('plan_snapshot', {}),
                'target_row': {
                    'key': transaction_file.pk,
                    'target_cents': cap.get('target_cents'),
                    'target_gst_cents': cap.get('target_gst_cents'),
                    'normal_cents': cap.get('normal_cents'),
                    'toward_cap_cents': cap.get('toward_cap_cents'),
                    'remaining_before_cents': cap.get('remaining_before_cents'),
                    'remaining_after_cents': cap.get('remaining_after_cents'),
                    'commission_source': cap.get('commission_source'),
                },
                'adjustment': _cap_json_safe(cap.get('adjustment') or {}),
                'lines': _cap_json_safe(cap.get('lines') or []),
                'invoice_before_gst_cents': cap.get('invoice_before_gst_cents'),
                'invoice_gst_cents': cap.get('invoice_gst_cents'),
                'invoice_total_cents': cap.get('invoice_total_cents'),
                'credit_before_gst_cents': cap.get('credit_before_gst_cents'),
                'credit_gst_cents': cap.get('credit_gst_cents'),
                'credit_total_cents': cap.get('credit_total_cents'),
                'invoice_obligation_id': (
                    invoice_obligation.pk if invoice_obligation is not None else None
                ),
                'credit_obligation_id': (
                    credit_obligation.pk if credit_obligation is not None else None
                ),
                'obligation_applications': _cap_json_safe([
                    {
                        'obligation_id': app['obligation'].pk,
                        'direction': app.get('direction'),
                        'amount_cents': app['amount_cents'],
                    }
                    for app in cap.get('obligation_plan', {}).get('applications', [])
                ]),
                'dues_requested_cents': cap.get('dues_requested_cents'),
                'dues_applied_cents': cap.get('dues_applied_cents'),
                'net_payout_cents': row['net_payout_cents'],
                'ledger_entries_created': len(ledger_result.get('entries') or []),
                'statement_note': (
                    'Original payout receipt; posted history is immutable and '
                    'later changes create separate signed adjustments.'
                ),
            }
            receipt = CapPayoutReceipt.objects.create(
                file=transaction_file,
                agent=agent,
                payout=payout,
                cap_period_start=cap['period_start'],
                cap_period_end=cap['period_end'],
                gross_commission_cents=row['gross_before_gst_cents'],
                gst_cents=row['gst_cents'],
                total_commission_cents=row['gross_including_gst_cents'],
                deduction_before_gst_cents=cap['deduction_before_gst_cents'],
                deduction_gst_cents=cap['deduction_gst_cents'],
                deduction_with_gst_cents=cap['deduction_with_gst_cents'],
                invoice_before_gst_cents=cap['invoice_before_gst_cents'],
                invoice_gst_cents=cap['invoice_gst_cents'],
                invoice_total_cents=cap['invoice_total_cents'],
                credit_before_gst_cents=cap['credit_before_gst_cents'],
                credit_gst_cents=cap['credit_gst_cents'],
                credit_total_cents=cap['credit_total_cents'],
                other_deductions_cents=cap['dues_applied_cents'],
                net_payout_cents=row['net_payout_cents'],
                preview_token=preview.get('preview_token', '')[:64],
                receipt_data=_cap_json_safe(receipt_data),
                idempotency_key=f'cap-receipt:{payout.idempotency_key}',
                created_by=actor,
            )
            created_receipts.append(receipt)
        transaction_file.payout_date = payout_date
        transaction_file.save(update_fields=['payout_date', 'updated_at'])
        AuditLog.record(
            actor, 'Agent payout pushed', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number}: payout recorded for '
            f'{len(created_payouts)} agent(s) dated {payout_date}. Cap-spec '
            'settlement lines, obligations and receipts posted in the same '
            'transaction. Office-confirmed record only; no bank transfer or '
            'trust debit was created.',
        )
    return {
        'already_posted': False,
        'rows': created_payouts,
        'receipts': created_receipts,
        'preview': preview,
    }


def push_file_payout(transaction_file, *, actor, payout_date, payment_method='e_transfer',
                     reference='', notes='', confirmed=False, preview_token=None):
    """Create immutable payout settlement from an explicit office confirmation.

    In activated cap-spec mode one outer atomic transaction settles all
    participants' payouts, cap ledger lines, invoices/credits and receipts.
    Legacy mode preserves its established behavior.
    """
    from agents.cap_engine import cap_spec_enabled
    if cap_spec_enabled():
        return _push_file_payout_cap_spec(
            transaction_file, actor=actor, payout_date=payout_date,
            payment_method=payment_method, reference=reference, notes=notes,
            confirmed=confirmed, preview_token=preview_token,
        )
    return _legacy_push_file_payout(
        transaction_file, actor=actor, payout_date=payout_date,
        payment_method=payment_method, reference=reference, notes=notes,
        confirmed=confirmed,
    )


def _legacy_push_file_payout(transaction_file, *, actor, payout_date,
                             payment_method='e_transfer', reference='',
                             notes='', confirmed=False):
    """Create immutable AgentPayout rows from an explicit office confirmation.

    No bank transfer, cheque, trust entry or TrustPayout is created. Repeated
    same-date submissions are idempotent; different-date rewrites require an
    audited payout correction.
    """
    from transactions.models import AgentPayout

    _require_admin(actor)
    if not confirmed:
        raise ValueError('Confirm the payout details before recording the push.')
    if payout_date is None:
        raise ValueError('Enter the actual payout date.')
    if payout_date > timezone.localdate():
        raise ValueError('The payout date cannot be in the future.')
    preview = payout_push_preview(transaction_file)
    if preview['blockers']:
        raise ValueError(' '.join(preview['blockers']))
    if not preview['rows']:
        raise ValueError('There is no agent payout breakdown to record.')
    required_date = preview.get('required_collection_date')
    if required_date is not None and payout_date < required_date:
        raise ValueError(
            'The agent payout date cannot be earlier than the applicable commission '
            f'collection or trust-to-chequing transfer date ({required_date.isoformat()}).'
        )
    key_base = f'payout-push:{transaction_file.pk}:{payout_date.isoformat()}'
    existing = list(AgentPayout.objects.filter(
        file=transaction_file, kind='payout', idempotency_key__startswith=key_base + ':',
    ).select_related('agent'))
    if existing:
        return {'already_posted': True, 'rows': existing, 'preview': preview}
    if AgentPayout.objects.filter(file=transaction_file, kind='payout').exists():
        raise ValueError(
            'A payout has already been pushed for this file on another date. '
            'Use an audited payout correction/adjustment instead of rewriting it.'
        )
    created = []
    try:
        with transaction.atomic():
            # Serialize concurrent push attempts on SQLite via a write update.
            from transactions.models import TransactionFile
            TransactionFile.objects.filter(pk=transaction_file.pk).update(
                updated_at=timezone.now(),
            )
            # Re-check prerequisites after acquiring the write transaction.
            preview = payout_push_preview(transaction_file)
            if preview['blockers']:
                raise ValueError(' '.join(preview['blockers']))
            required_date = preview.get('required_collection_date')
            if required_date is not None and payout_date < required_date:
                raise ValueError(
                    'The agent payout date cannot be earlier than the applicable '
                    'commission collection or trust-to-chequing transfer date '
                    f'({required_date.isoformat()}).'
                )
            for row in preview['rows']:
                if row.get('has_posted_payout'):
                    raise ValueError(
                        f"A payout is already posted for {row['agent'].full_name}."
                    )
                created.append(AgentPayout.objects.create(
                    file=transaction_file,
                    agent=row['agent'],
                    kind='payout',
                    side=row.get('side', ''),
                    gross_commission_cents=row['gross_before_gst_cents'],
                    gst_cents=row['gst_cents'],
                    total_commission_cents=row['gross_including_gst_cents'],
                    office_split_cents=row['office_split_cents'],
                    other_deductions_cents=row['other_deductions_cents'],
                    net_payout_cents=row['net_payout_cents'],
                    payout_date=payout_date,
                    payment_method=payment_method or 'e_transfer',
                    reference=(reference or '').strip(),
                    notes=(notes or '').strip(),
                    idempotency_key=f'{key_base}:{row["agent"].pk}',
                    created_by=actor,
                ))
            update_fields = ['updated_at']
            transaction_file.payout_date = payout_date
            update_fields.append('payout_date')
            transaction_file.save(update_fields=update_fields)
            AuditLog.record(
                actor, 'Agent payout pushed', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number}: payout recorded for '
                f'{len(created)} agent(s) dated {payout_date}. Office-confirmed record only; '
                'no bank transfer or trust debit was created.',
            )
    except Exception as exc:
        # Handle a concurrent identical insert gracefully.
        existing = list(AgentPayout.objects.filter(
            file=transaction_file, kind='payout', idempotency_key__startswith=key_base + ':',
        ).select_related('agent'))
        if existing and len(existing) == len(preview['rows']):
            return {'already_posted': True, 'rows': existing, 'preview': preview}
        raise exc
    return {'already_posted': False, 'rows': created, 'preview': preview}


def correct_agent_payout(payout, *, actor, adjustment_date, amount_cents, reason,
                         reference=''):
    """Record an immutable adjustment/reversal rather than editing posted payout."""
    from transactions.models import AgentPayout

    _require_admin(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for the payout correction.')
    if amount_cents is None or amount_cents == 0:
        raise ValueError('Enter a non-zero correction amount (negative credits the agent).')
    if adjustment_date is None:
        raise ValueError('Enter the adjustment date.')
    key = (
        f'payout-adjust:{payout.pk}:{adjustment_date.isoformat()}:'
        f'{amount_cents}:{reference.strip()}'
    )
    existing = AgentPayout.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return existing, True
    with transaction.atomic():
        adjustment = AgentPayout.objects.create(
            file=payout.file,
            agent=payout.agent,
            kind='adjustment',
            side=payout.side,
            net_payout_cents=amount_cents,
            payout_date=adjustment_date,
            payment_method='other',
            reference=(reference or '').strip(),
            notes=reason,
            adjusts=payout,
            idempotency_key=key,
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Agent payout correction recorded', 'AgentPayout', adjustment.pk,
            f'{payout.file.file_number}: adjustment {format_cad_cents(amount_cents)} '
            f'for {payout.agent.full_name} against payout #{payout.pk}. Reason: {reason}',
        )
    return adjustment, False


def agent_payout_status(transaction_file):
    """Return posted payout totals per agent and file total."""
    totals = {}
    for payout in transaction_file.agent_payouts.all():
        bucket = totals.setdefault(payout.agent_id, {'net_cents': 0, 'has_payout': False})
        bucket['net_cents'] += payout.net_payout_cents or 0
        if payout.kind == 'payout':
            bucket['has_payout'] = True
    return totals


# -- review + finalize atomically ----------------------------------------

def approve_and_finalize_file(transaction_file, *, actor, office_data=None):
    """One atomic office action: approve review and open billing.

    Records both state meanings separately and never posts cap/trust/payment
    entries. No-op/idempotent if the file already reached approved+active.
    """
    from billing.services import refresh_file_commission
    from transactions.models import AgentFileAction

    _require_admin(actor)
    if transaction_file.review_status == 'approved' and transaction_file.status == 'active':
        return {'already_finalized': True, 'file': transaction_file}
    if not transaction_file.is_agent_created:
        raise ValueError('Only agent-created submitted files use this combined review action.')
    if transaction_file.review_status != 'under_review':
        raise ValueError('Only files submitted for review (Need Review) can be approved and finalized.')
    if transaction_file.status != 'pending':
        raise ValueError('Only Pending files can be finalized for billing.')
    previous_commission_note = transaction_file.commission_note
    if office_data:
        for field, value in office_data.items():
            setattr(transaction_file, field, value)
    if transaction_file.sale_price_cents is None or transaction_file.sale_price_cents <= 0:
        raise ValueError('Enter a sale price greater than zero before finalizing for billing.')
    if transaction_file.expected_agent_payout_cents is not None and \
            transaction_file.expected_agent_payout_cents < 0:
        raise ValueError('Expected agent payout cannot be negative.')
    if transaction_file.pending_date and transaction_file.close_date and \
            transaction_file.close_date < transaction_file.pending_date:
        raise ValueError('Close Date cannot be earlier than the Pending Date.')
    now = timezone.now()
    agent = getattr(transaction_file.created_by, 'agent_profile', None) or transaction_file.agent
    with transaction.atomic():
        transaction_file.review_status = 'approved'
        transaction_file.reviewed_by = actor
        transaction_file.reviewed_at = now
        transaction_file.corrections_requested_at = None
        transaction_file.deal_type_review_flagged = False
        transaction_file.status = 'active'
        if transaction_file.billing_pushed_on is None:
            transaction_file.billing_pushed_on = timezone.localdate()
        transaction_file.save()
        transaction_file.review_comments.filter(is_resolved=False).update(
            is_resolved=True, resolved_at=now, resolved_by=actor,
        )
        AgentFileAction.record(
            transaction_file, 'approved', actor=actor, agent=agent,
            detail='Approved and finalized for billing; review and transaction status recorded separately.',
        )
        # Commission draft snapshot only — explicitly no cap posting, trust
        # debit, payment or bank action on approval/finalization.
        refresh_file_commission(transaction_file, actor=None)
        if transaction_file.commission_note != previous_commission_note:
            AuditLog.record(
                actor, 'Commission note updated', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number}: office-only commission note changed during '
                'review finalization; content not audited.',
            )
        AuditLog.record(
            actor, 'Agent file approved and finalized for billing',
            'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} — {transaction_file.address}; review approved, '
            'billing opened. No cap/trust/payment posting was created automatically.',
        )
    return {'already_finalized': False, 'file': transaction_file}


# -- completion workflow --------------------------------------------------

def file_completion_blockers(transaction_file):
    """Actionable checklist explaining why a file cannot be Completed/100%."""
    from billing.services import billing_sides_summary, billing_totals_summary
    from transactions.services import trust_current_balance_cents
    from transactions.models import NonTrustReceipt, TrustFileProfile, TrustPayout

    blockers = []
    if transaction_file.status in {'void', 'cancelled'}:
        blockers.append('Voided or cancelled files cannot be completed.')
    if not transaction_file.is_agent_created and transaction_file.review_status != 'approved':
        blockers.append('File review/approval is not complete.')
    if transaction_file.is_agent_created and transaction_file.review_status != 'approved':
        blockers.append('Review/approval is not complete.')
    if transaction_file.status not in {'active', 'sold'}:
        blockers.append('Finalize the file for billing before completing it.')
    if transaction_file.is_completed:
        return []  # idempotent completed state
    sides = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides)
    if not totals['complete'] or totals['total_cents'] <= 0:
        blockers.append('Complete both Billing sides before completing the file.')
    profile = TrustFileProfile.objects.filter(file=transaction_file).first()
    if profile is not None and profile.status == 'on_hold':
        blockers.append('Resolve the trust hold/dispute before completing the file.')
    if transaction_file.trust_payouts.filter(
        payment_type__in=['nsf_reversal', 'correction_reversal'],
        reverses_deposit__isnull=False,
    ).exists():
        # An NSF reversal is an unresolved financial event even if later funds
        # happen to make the ledger non-negative.
        profile_ref = TrustFileProfile.objects.filter(file=transaction_file).first()
        if profile_ref is None or profile_ref.status != 'open':
            blockers.append('Resolve the NSF shortfall and any related trust hold before completion.')
    trust_balance = trust_current_balance_cents(transaction_file)
    if trust_balance != 0:
        # Do not print the trust amount in the general file context: agents
        # must never see trust data, and this checklist is built for admins.
        blockers.append(
            'Trust balance must be resolved to zero (returned or disbursed through the '
            'admin-only Trust tab) before completion.'
        )
    from transactions.trust_workflow import cleared_available_cents
    if cleared_available_cents(transaction_file) < 0:
        blockers.append(
            'Available cleared funds show a financial shortfall. Resolve the '
            'shortfall before completing the file.'
        )
    from transactions.services import (
        WORKFLOW_BUYER_RESALE, buyer_commission_collection_summary,
        commission_payout_summary, transaction_workflow,
    )
    payout_summary = commission_payout_summary(transaction_file)
    if (
        payout_summary.get('applies') and payout_summary.get('started')
        and payout_summary.get('outside_required_cents', 0)
        > payout_summary.get('outside_paid_cents', 0)
    ):
        blockers.append(
            'Pay the required outside brokerage share in full before completing the file.'
        )
    from agents.cap_engine import cap_spec_enabled
    from agents.models import CapPayoutReceipt
    from transactions.services import assigned_agents

    posted = agent_payout_status(transaction_file)
    if cap_spec_enabled():
        # Posted settlement snapshot + separate subsequent adjustments decide
        # completion; a changing forecast never rewrites a completed payout.
        prereq = payout_collection_prerequisites(transaction_file)
        blockers.extend(prereq.get('blockers') or [])
        for agent in assigned_agents(transaction_file):
            bucket = posted.get(agent.pk)
            if not bucket or not bucket['has_payout']:
                blockers.append(
                    f'Record the office-confirmed payout Push for {agent.full_name} '
                    'before completion (a receipt is persisted even when no cap fee is due).'
                )
            elif not CapPayoutReceipt.objects.filter(
                file=transaction_file, agent=agent, payout__kind='payout',
            ).exists():
                blockers.append(
                    f'The payout receipt for {agent.full_name} is missing from the '
                    'commission cap settlement; review before completion.'
                )
    else:
        preview = payout_push_preview(transaction_file)
        if preview['blockers']:
            blockers.extend(preview['blockers'])
        for row in preview['rows']:
            agent = row['agent']
            expected = row.get('net_payout_cents') or 0
            if expected > 0:
                bucket = posted.get(agent.pk)
                if not bucket or not bucket['has_payout']:
                    blockers.append(
                        f'Record the office-confirmed payout Push for {agent.full_name} before completion.'
                    )
                elif bucket['net_cents'] < expected:
                    blockers.append(
                        f'Recorded payout for {agent.full_name} is less than the expected net payout '
                        f'({format_cad_cents(bucket["net_cents"])} of {format_cad_cents(expected)}).'
                    )
    # Office collection proof: only eligible buyer commission receipts for
    # Buyer Resale count; an "other" non-trust receipt never satisfies it.
    workflow_kind = transaction_workflow(transaction_file)
    collection_summary = buyer_commission_collection_summary(
        transaction_file, expected_cents=totals.get('total_cents') or 0,
    )
    has_eligible_commission = bool(
        workflow_kind == WORKFLOW_BUYER_RESALE
        and collection_summary['eligible_received_cents'] > 0
        and collection_summary['outstanding_cents'] == 0
    )
    has_trust_transfer = TrustPayout.objects.filter(
        file=transaction_file, payment_type__in=['brokerage_account', 'trust_return'],
        date_paid__isnull=False, amount_cents__isnull=False,
    ).exists()
    if totals['total_cents'] > 0 and not (has_eligible_commission or has_trust_transfer):
        blockers.append(
            'Record the office collection proof: eligible buyer commission received '
            'into chequing or a posted trust transfer/return to the brokerage before completion.'
        )
    unresolved_corrections = transaction_file.review_comments.filter(
        is_correction_request=True, is_resolved=False,
    ).exists()
    if unresolved_corrections:
        blockers.append('Resolve or resubmit outstanding correction requests before completion.')
    return blockers


def complete_file(transaction_file, *, actor):
    from transactions.models import AgentFileAction

    _require_admin(actor)
    if transaction_file.is_completed:
        return transaction_file
    blockers = file_completion_blockers(transaction_file)
    if blockers:
        raise ValueError(' '.join(blockers))
    now = timezone.now()
    from transactions.models import TrustFileProfile
    with transaction.atomic():
        transaction_file.completed_at = now
        transaction_file.completed_by = actor
        transaction_file.save(update_fields=['completed_at', 'completed_by', 'updated_at'])
        profile = TrustFileProfile.objects.filter(file=transaction_file).first()
        if profile is not None and profile.status != 'closed':
            previous = profile.status
            profile.status = 'closed'
            profile.hold_reason = ''
            profile.updated_by = actor
            profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
            AuditLog.record(
                actor, 'Trust file closed', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number}: trust ledger closed at zero '
                f'balance on file completion ({previous} -> closed).',
            )
        AuditLog.record(
            actor, 'File completed', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} marked Completed / 100%. Financial editing locked.',
        )
    return transaction_file


def reopen_file_completion(transaction_file, *, actor, reason):
    _require_admin(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for reopening the completed file.')
    if not transaction_file.is_completed:
        raise ValueError('This file is not marked completed.')
    from transactions.models import TrustFileProfile
    with transaction.atomic():
        transaction_file.completed_at = None
        transaction_file.completed_by = None
        transaction_file.save(update_fields=['completed_at', 'completed_by', 'updated_at'])
        profile = TrustFileProfile.objects.filter(file=transaction_file).first()
        if profile is not None and profile.status == 'closed':
            profile.status = 'open'
            profile.updated_by = actor
            profile.save(update_fields=['status', 'updated_by', 'updated_at'])
            AuditLog.record(
                actor, 'Trust file reopened', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number}: trust ledger reopened with completion. Reason: {reason}',
            )
        AuditLog.record(
            actor, 'File completion reopened', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number}: completion reopened. Reason: {reason}',
        )
    return transaction_file


# -- agent draft file void -------------------------------------------------

def void_agent_draft_file(transaction_file, *, actor, reason='', resulting_stage=''):
    """Void an agent's eligible draft file and preserve all history.

    Only draft files created by the signed-in agent can be voided here. The
    file stays in the database with status Void and its original data/actions.
    If the file is linked to a Customer CRM contact, the agent's explicit
    Contact/Lead choice updates the linked person's stage while preserving the
    A-D label, notes, activities, referrals and linked files.
    """
    from crm.models import CrmContact
    from crm.services import normalize_void_resulting_stage
    from transactions.models import AgentFileAction, TransactionFile
    from transactions.services import files_for_user, void_file_blocker

    if actor is None or getattr(actor, 'role', None) != 'agent':
        raise PermissionError('Only the owning agent can void this draft file.')
    agent = getattr(actor, 'agent_profile', None)
    if agent is None or transaction_file.created_by_id != actor.id:
        raise PermissionError('Only the owning agent can void this draft file.')
    if not files_for_user(actor).filter(pk=transaction_file.pk).exists():
        raise PermissionError('This file is not assigned to you.')

    with transaction.atomic():
        locked = TransactionFile.objects.select_for_update().select_related(
            'primary_crm_contact',
        ).get(pk=transaction_file.pk)
        if locked.created_by_id != actor.id:
            raise PermissionError('Only the owning agent can void this draft file.')
        if locked.status == 'void':
            return {
                'already_voided': True,
                'file': locked,
                'resulting_stage': '',
                'resulting_stage_label': '',
            }
        if (
            locked.review_status != 'draft'
            or locked.status != 'pending'
            or locked.is_completed
        ):
            raise ValueError(
                'Only draft files that have not been submitted, reviewed, finalized '
                'or completed can be voided by an agent.'
            )
        blocker = void_file_blocker(locked)
        if blocker:
            raise ValueError(blocker)

        contact = locked.primary_crm_contact
        linked_customer = bool(
            contact is not None
            and contact.classification == 'customer'
            and contact.archived_at is None
        )
        target_stage = None
        target_label = ''
        if linked_customer:
            target_stage = normalize_void_resulting_stage(resulting_stage)
            if target_stage not in {'database', 'lead'}:
                raise ValueError(
                    'Choose whether the ongoing linked person should be a Contact or a Lead.'
                )
            target_label = 'Contact' if target_stage == 'database' else 'Lead'
        reason = (reason or '').strip()
        now = timezone.now()
        updated = TransactionFile.objects.filter(
            pk=locked.pk, status='pending', review_status='draft',
        ).update(
            status='void',
            status_reason=reason,
            status_changed_at=now,
            status_changed_by=actor,
            updated_at=now,
        )
        if updated != 1:
            locked.refresh_from_db()
            if locked.status == 'void':
                return {
                    'already_voided': True,
                    'file': locked,
                    'resulting_stage': '',
                    'resulting_stage_label': '',
                }
            raise ValueError('This file changed before it could be voided. Refresh and try again.')
        locked.refresh_from_db()

        if linked_customer and contact is not None:
            contact = CrmContact.objects.get(pk=contact.pk)
            previous_pipeline = contact.pipeline_status
            contact.classification = target_stage
            if previous_pipeline not in {'active', 'pending'}:
                contact.pipeline_status = 'active'
                contact.save(update_fields=['classification', 'pipeline_status', 'updated_at'])
            else:
                contact.save(update_fields=['classification', 'updated_at'])
            AuditLog.record(
                actor, 'CRM contact stage changed after file void', 'CRMContact',
                contact.pk,
                f'Linked Customer changed to {target_label} after voiding file '
                f'{locked.file_number}. A–D label, notes, activities, referrals and '
                'linked files preserved; private contact content is not recorded.',
            )

        AgentFileAction.record(
            locked, 'voided', actor=actor, agent=agent,
            detail=(
                f'Draft voided by agent: {locked.address}. '
                f'Linked person resulting stage: {target_label or "unchanged"}.'
            ),
            snapshot={
                'resulting_crm_stage': target_stage or '',
                'resulting_crm_stage_label': target_label,
                'primary_crm_contact': (
                    locked.primary_crm_contact.name
                    if locked.primary_crm_contact else ''
                ),
                'primary_crm_contact_role': locked.primary_crm_contact_role,
            },
        )
        AuditLog.record(
            actor, 'Agent draft file voided', 'TransactionFile', locked.pk,
            f'{locked.file_number} — {locked.address}. '
            f'Reason: {reason or "not provided"}. '
            f'Resulting linked person stage: {target_label or "unchanged"}. '
            'File retained with Void status; no financial or trust records changed.',
        )
    return {
        'already_voided': False,
        'file': locked,
        'resulting_stage': target_stage or '',
        'resulting_stage_label': target_label,
    }
