"""Office workflows: assignments, allocations, waivers, conditions, payouts, completion."""
import hashlib
import json
import secrets
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.core.signing import BadSignature
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from core.money import format_cad_cents, from_cents, round_money, to_cents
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
            for agent_id, side_name in sorted(desired):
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
        from agents.cap_engine import compute_side_allocation_amounts
        computed_amounts = compute_side_allocation_amounts(
            sorted(agent.pk for agent in agents),
            {agent.pk: allocations.get(agent.pk) for agent in agents},
            available,
        )
        if len(agents) == 1 and agents[0].pk not in allocations:
            computed_amounts[agents[0].pk] = available
        total_allocated = 0
        missing = False
        for agent in agents:
            allocation = allocations.get(agent.pk)
            amount = computed_amounts.get(agent.pk)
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
    from agents.cap_engine import compute_side_allocation_amounts
    allocation_map = {
        assigned.pk: (proposed if assigned.pk == agent.pk else existing.get(assigned.pk))
        for assigned in assigned_agents
    }
    computed_amounts = compute_side_allocation_amounts(
        sorted(assigned.pk for assigned in assigned_agents), allocation_map, available,
    )
    total = 0
    for assigned in assigned_agents:
        amount = computed_amounts.get(assigned.pk)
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


def _breakdown_for_amounts(transaction_file, agent, gross_before_cents, gst_cents, waived=False):
    """Deterministic existing-calculator preview for one agent share.

    Shows pre-GST/GST/total and the legacy office split/net calculation. It
    does not post anything; cap treatment stays separately displayed.
    """
    from billing.services import legacy_cap_position, percentage_office_split
    total_cents = gross_before_cents + gst_cents
    if waived:
        office_split = 0
        cap_status = 'waived'
    elif agent.plan == 'fixed':
        office_split = min(agent.fixed_fee_cents, total_cents) if total_cents else 0
        cap_status = 'fixed'
    else:
        before, posting = legacy_cap_position(transaction_file, agent)
        split, _, cap_status = percentage_office_split(
            agent, before, agent.split_percentage, gross_before_cents, total_cents,
            historical=posting is not None and not posting.excludes_gst,
        )
        office_split = min(split, total_cents)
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
        WORKFLOW_BUYER_SHAY_RESTRICTED, WORKFLOW_PAYOUT_APPLIES,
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
    from transactions.services import pending_payout_issue
    if pending_payout_issue(transaction_file):
        blockers.append('Resolve the outstanding file issue before recording an agent payout.')
    trust_financial_state = financial_shortfall_state(transaction_file)
    if trust_financial_state['on_hold'] or trust_financial_state['shortfall_cents'] > 0:
        blockers.append(
            'Resolve the trust financial hold or shortfall and complete the '
            'documented review before recording an agent payout.'
        )
        prerequisite_status = 'Trust financial hold active'

    if workflow == WORKFLOW_BUYER_RESALE:
        collection_summary = buyer_commission_collection_summary(transaction_file)
        commission_collection = collection_summary
        required_date = collection_summary['collection_date']
        if expected_cents > 0 and not collection_summary['has_eligible_receipt']:
            blockers.append(
                'Record the buyer-side commission received into brokerage chequing '
                'before recording the agent payout.'
            )
            prerequisite_status = 'Commission collection outstanding'
        elif collection_summary['status'] == 'Commission not entered yet.':
            prerequisite_status = collection_summary['status']
        elif (collection_summary['outstanding_cents'] or 0) > 0:
            blockers.append(
                'Buyer commission collected into chequing is less than the expected '
                'commission. Record the remaining office collection before agent payout.'
            )
            prerequisite_status = 'Commission collection incomplete'
        else:
            prerequisite_status = 'Commission collected into chequing'

    elif workflow in WORKFLOW_PAYOUT_APPLIES:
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
        elif summary.get('waiting_cheque'):
            blockers.append('Confirm the outstanding cheque deposit before recording an agent payout.')
            prerequisite_status = 'Cheque deposit pending'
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
        elif (
            summary['workflow'] != 'completed'
            or (
                workflow != WORKFLOW_BUYER_NEW_HOME
                and summary['current_cents'] > 0
            )
        ):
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
    previous_adjustments_pre = sum(
        int(line.get('amount_cents') or 0)
        for line in lines if line.get('kind') == 'adjustment'
    )
    previous_adjustments_gst = sum(
        int(line.get('gst_cents') or 0)
        for line in lines if line.get('kind') == 'adjustment'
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
        'previous_adjustments_before_gst_cents': previous_adjustments_pre,
        'previous_adjustments_gst_cents': previous_adjustments_gst,
        'previous_adjustments_total_cents': previous_adjustments_pre + previous_adjustments_gst,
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
        'previous_adjustments_before_gst_cents': previous_adjustments_pre,
        'previous_adjustments_gst_cents': previous_adjustments_gst,
        'previous_adjustments_total_cents': previous_adjustments_pre + previous_adjustments_gst,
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


PREVIEW_CONFIRM_SALT = 'transactions.payout-push.preview-confirmation'
DEFAULT_PREVIEW_TTL_SECONDS = 900


class PreviewConfirmationError(ValueError):
    """Rejected preview confirmation with a stable code and safe message."""

    def __init__(self, code, message, *, changed_categories=None):
        super().__init__(message)
        self.code = code
        self.changed_categories = list(changed_categories or [])


def _iso(value):
    if value is None:
        return None
    return value.isoformat()


def _canonical_json(value):
    return json.dumps(
        _cap_json_safe(value), sort_keys=True, separators=(',', ':'), default=str,
    )


def _digest(value):
    return hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()


def _preview_ttl_seconds():
    try:
        value = int(getattr(settings, 'PAYOUT_PREVIEW_TTL_SECONDS', DEFAULT_PREVIEW_TTL_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_PREVIEW_TTL_SECONDS
    return max(1, value)


def _preview_category_labels():
    return {
        'transaction': 'Transaction information changed.',
        'qualifying_dates': 'Commission date changed.',
        'commission': 'Commission amount updated.',
        'allocation': 'Agent allocation changed.',
        'collection': 'Collection updated.',
        'cap_plan': 'Commission plan or cap period changed.',
        'cap_calculation': 'Cap adjustment updated.',
        'obligations': 'Outstanding balance updated.',
        'final_payment': 'Payout amount or payment details updated.',
        'configuration': 'Financial configuration changed.',
    }


def _preview_snapshot(transaction_file, preview):
    """Deterministic material snapshot for preview confirmation/invalidation.

    Includes every authoritative input that can affect financial eligibility,
    cap attribution or settlement. Deliberately excludes possession dates,
    payout-date inputs (validated separately), contact notes, comments,
    timestamps such as updated_at and other non-financial text.
    """
    from agents.cap_engine import (
        CapDealOverride, CapLedgerEntry, CapObligation, CapObligationSettlement,
        CapPlanPeriod, DEADLINE_FIELDS,
    )
    from billing.models import BillingSide, FileMonthlyDueDeduction
    from transactions.models import (
        AgentPayout, FileAgentAllocation, SplitWaiver, TrustFileProfile,
    )
    recon = preview.get('reconciliation')
    if recon is None:
        from agents.reconciliation import commission_reconciliation
        recon = commission_reconciliation(transaction_file)
    config = BusinessConfig.get_singleton()
    agent_ids = sorted({
        row['agent'].pk for row in preview.get('rows', [])
        if row.get('agent') is not None
    })
    categories = {}
    categories['transaction'] = {
        'file_id': transaction_file.pk,
        'file_number': transaction_file.file_number,
        'status': transaction_file.status,
        'review_status': transaction_file.review_status,
        'representation': transaction_file.representation,
        'deal_type': transaction_file.deal_type,
        'is_completed': bool(transaction_file.is_completed),
        'workflow': recon.get('workflow'),
        'created_at': _iso(transaction_file.created_at),
    }
    profile = TrustFileProfile.objects.filter(file=transaction_file).first()
    overrides = list(CapDealOverride.objects.filter(
        file=transaction_file,
    ).order_by('agent_id', 'pk'))
    override_rows = [
        {
            'agent_id': item.agent_id,
            'expected_commission_cents': item.expected_commission_cents,
            'actual_commission_cents': item.actual_commission_cents,
            'qualifying_date': _iso(item.qualifying_date),
            'qualifying_date_source': item.qualifying_date_source or '',
        }
        for item in overrides
    ]
    override_by_agent = {item.agent_id: item for item in overrides}
    qualifying_agents = []
    for agent_id in agent_ids:
        row = next(r for r in preview.get('rows', []) if r['agent'].pk == agent_id)
        cap = row.get('cap_settlement', {})
        override = override_by_agent.get(agent_id)
        qualifying_agents.append({
            'agent_id': agent_id,
            'cap_date': _iso(cap.get('cap_date')),
            'cap_date_source': cap.get('cap_date_source') or '',
            'override_qualifying_date': _iso(getattr(override, 'qualifying_date', None)),
            'override_source': getattr(override, 'qualifying_date_source', '') or '',
            'period_id': (
                cap.get('period').pk if hasattr(cap.get('period'), 'pk')
                else None
            ),
            'period_start': _iso(cap.get('period_start')),
            'period_end': _iso(cap.get('period_end')),
        })
    categories['qualifying_dates'] = {
        'condition_removal_date': _iso(transaction_file.condition_removal_date),
        'deadlines': {
            field_name: _iso(getattr(transaction_file, field_name, None))
            for field_name in DEADLINE_FIELDS
        },
        'trust_acceptance_date': _iso(getattr(profile, 'acceptance_date', None)),
        'trust_profile_status': getattr(profile, 'status', ''),
        'trust_hold_reason': getattr(profile, 'hold_reason', '') or '',
        'overrides': override_rows,
        'agents': qualifying_agents,
    }
    billing_sides = []
    for side in BillingSide.objects.filter(file=transaction_file).order_by('side', 'pk'):
        billing_sides.append({
            'side': side.side,
            'agent_id': side.agent_id,
            'commission_mode': side.commission_mode,
            'entered_value': str(side.entered_value) if side.entered_value is not None else None,
            'percentage_base_cents': side.percentage_base_cents,
            'calculation_state': side.calculation_state,
            'commission_amount_cents': side.commission_amount_cents,
            'gst_cents': side.gst_cents,
            'total_cents': side.total_cents,
        })
    allocations = [
        {
            'id': item.pk,
            'file_id': item.file_id,
            'agent_id': item.agent_id,
            'side': item.side,
            'allocation_type': item.allocation_type,
            'percentage': str(item.percentage) if item.percentage is not None else None,
            'fixed_amount_cents': item.fixed_amount_cents,
        }
        for item in FileAgentAllocation.objects.filter(
            file=transaction_file,
        ).order_by('side', 'agent_id', 'pk')
    ]
    waivers = [
        {
            'id': item.pk,
            'agent_id': item.agent_id,
            'side': item.side,
            'active': bool(item.active),
        }
        for item in SplitWaiver.objects.filter(file=transaction_file).order_by('pk')
    ]
    dues = [
        {
            'agent_id': item.agent_id,
            'amount_cents': item.amount_cents,
        }
        for item in FileMonthlyDueDeduction.objects.filter(
            file=transaction_file,
        ).order_by('agent_id', 'pk')
    ]
    recon_agents = [
        {
            'agent_id': item['agent_id'],
            'sides': item['sides'],
            'share_complete': bool(item['share'].get('complete')),
            'allocation_errors': item['share'].get('allocation_errors') or [],
            'waived_sides': item['waived_sides'],
            'base_billing_commission_cents': item['base_billing_commission_cents'],
            'base_billing_gst_cents': item['base_billing_gst_cents'],
            'base_billing_total_cents': item['base_billing_total_cents'],
            'expected_commission_cents': item['expected_commission_cents'],
            'actual_commission_cents': item['actual_commission_cents'],
            'effective_commission_cents': item['effective_commission_cents'],
            'effective_gst_cents': item['effective_gst_cents'],
            'effective_total_cents': item['effective_total_cents'],
            'effective_commission_source': item['effective_commission_source'],
            'gst_rate': item['gst_rate'],
            'allocation_summary': item['allocation_summary'],
        }
        for item in recon.get('agents', [])
    ]
    categories['commission'] = {
        'saved_billing_commission_cents': recon.get('saved_billing_commission_cents'),
        'saved_billing_gst_cents': recon.get('saved_billing_gst_cents'),
        'saved_billing_total_cents': recon.get('saved_billing_total_cents'),
        'outside_brokerage_commission_cents': recon.get('outside_brokerage_commission_cents'),
        'outside_brokerage_gst_cents': recon.get('outside_brokerage_gst_cents'),
        'outside_brokerage_total_cents': recon.get('outside_brokerage_total_cents'),
        'effective_commission_cents': recon.get('effective_commission_cents'),
        'effective_gst_cents': recon.get('effective_gst_cents'),
        'effective_total_cents': recon.get('effective_total_cents'),
        'billing_difference_cents': recon.get('billing_difference_cents'),
        'billing_sides': billing_sides,
        'agents': recon_agents,
        'overrides': override_rows,
        'monthly_dues': dues,
    }
    categories['allocation'] = {
        'side_agent_ids': {
            side_name: [
                member.pk for member in side_agent_lists_for_snapshot(transaction_file, side_name)
            ]
            for side_name in ('buyer', 'seller')
        },
        'allocations': allocations,
        'waivers': waivers,
        'monthly_dues': dues,
        'agents': recon_agents,
    }
    sources = []
    for source in recon.get('eligible_collection_sources', []):
        sources.append({
            'kind': source.get('kind'),
            'id': source.get('id'),
            'date': _iso(source.get('date')),
            'amount_cents': source.get('amount_cents'),
            'reference': source.get('reference'),
            'source': source.get('source'),
        })
    transfer_rows = [
        {
            'id': row.get('id'),
            'date': _iso(row.get('date')),
            'amount_cents': row.get('amount_cents'),
            'reference': row.get('reference'),
            'eligible': row.get('eligible'),
            'reversed': row.get('reversed'),
            'void': row.get('void'),
        }
        for row in recon.get('transfer_rows', [])
    ]
    receipt_rows = [
        {
            'id': row.get('id'),
            'date': _iso(row.get('date')),
            'amount_cents': row.get('amount_cents'),
            'reference': row.get('reference'),
            'source': row.get('source'),
            'eligible': row.get('eligible'),
        }
        for row in recon.get('receipt_rows', [])
    ]
    categories['collection'] = {
        'workflow': recon.get('workflow'),
        'required_collection_cents': recon.get('required_collection_cents'),
        'confirmed_collection_cents': recon.get('confirmed_collection_cents'),
        'outstanding_collection_cents': recon.get('outstanding_collection_cents'),
        'overcollection_cents': recon.get('overcollection_cents'),
        'required_collection_date': _iso(recon.get('required_collection_date')),
        'prerequisite_status': recon.get('prerequisite_status'),
        'collection_blockers': recon.get('collection_blockers'),
        'collection_prerequisites': {
            'blockers': recon.get('collection_prerequisites', {}).get('blockers', []),
            'prerequisite_status': recon.get('collection_prerequisites', {}).get(
                'prerequisite_status', '',
            ),
            'required_collection_date': _iso(
                recon.get('collection_prerequisites', {}).get('required_collection_date')
            ),
        },
        'eligible_sources': sources,
        'transfer_rows': transfer_rows,
        'receipt_rows': receipt_rows,
        'blockers': recon.get('blockers'),
    }
    periods = [
        {
            'id': item.pk,
            'agent_id': item.agent_id,
            'plan': item.plan,
            'split_percentage': str(item.split_percentage) if item.split_percentage is not None else None,
            'fixed_fee_cents': item.fixed_fee_cents,
            'annual_cap_cents': item.annual_cap_cents,
            'fee_after_cap_cents': item.fee_after_cap_cents,
            'gst_rate': str(item.gst_rate),
            'effective_from': _iso(item.effective_from),
            'effective_to': _iso(item.effective_to),
        }
        for item in CapPlanPeriod.objects.filter(
            agent_id__in=agent_ids or [-1],
        ).order_by('agent_id', 'effective_from', 'pk')
    ]
    categories['cap_plan'] = {'periods': periods}
    ledger_rows = [
        {
            'id': entry.pk,
            'agent_id': entry.agent_id,
            'deal_id': entry.deal_id,
            'deal_key': entry.deal_key,
            'plan_period_id': entry.plan_period_id,
            'cap_period_start': _iso(entry.cap_period_start),
            'cap_period_end': _iso(entry.cap_period_end),
            'source_date': _iso(entry.source_date),
            'entry_type': entry.entry_type,
            'amount_cents': entry.amount_cents,
            'gst_cents': entry.gst_cents,
            'settlement_type': entry.settlement_type,
            'settling_payout_id': entry.settling_payout_id,
            'obligation_id': entry.obligation_id,
            'payout_key': entry.payout_key,
            'idempotency_key': entry.idempotency_key,
        }
        for entry in CapLedgerEntry.objects.filter(
            agent_id__in=agent_ids or [-1],
        ).order_by('agent_id', 'cap_period_start', 'pk')
    ]
    row_snapshots = []
    for row in sorted(preview.get('rows', []), key=lambda item: item['agent'].pk):
        cap = row.get('cap_settlement', {})
        targets = []
        for target in cap.get('targets') or []:
            if isinstance(target, dict):
                targets.append({
                    'key': str(target.get('key')),
                    'deal_key': target.get('deal_key'),
                    'cap_date': _iso(target.get('cap_date')),
                    'cap_date_source': target.get('cap_date_source'),
                    'commission_cents': target.get('commission_cents'),
                    'commission_source': target.get('commission_source'),
                    'collapsed': bool(target.get('collapsed')),
                    'normal_cents': target.get('normal_cents'),
                    'target_cents': target.get('target_cents'),
                    'toward_cap_cents': target.get('toward_cap_cents'),
                    'gst_cents': target.get('gst_cents'),
                    'remaining_before_cents': target.get('remaining_before_cents'),
                    'remaining_after_cents': target.get('remaining_after_cents'),
                    'gst_rate': str(target.get('gst_rate')),
                })
        lines = [
            {
                'key': str(line.get('key')),
                'kind': line.get('kind'),
                'cap_date': _iso(line.get('cap_date')),
                'amount_cents': line.get('amount_cents'),
                'gst_cents': line.get('gst_cents'),
                'target_cents': line.get('target_cents'),
                'target_gst_cents': line.get('target_gst_cents'),
                'already_charged_cents': line.get('already_charged_cents'),
                'already_charged_gst_cents': line.get('already_charged_gst_cents'),
                'collapsed': bool(line.get('collapsed')),
            }
            for line in cap.get('lines') or []
        ]
        row_snapshots.append({
            'agent_id': row['agent'].pk,
            'sides': row.get('sides'),
            'gross_before_gst_cents': row.get('gross_before_gst_cents'),
            'gst_cents': row.get('gst_cents'),
            'gross_including_gst_cents': row.get('gross_including_gst_cents'),
            'office_split_cents': row.get('office_split_cents'),
            'other_deductions_cents': row.get('other_deductions_cents'),
            'net_payout_cents': row.get('net_payout_cents'),
            'classification': row.get('classification'),
            'blockers': row.get('blockers'),
            'warnings': row.get('warnings'),
            'cap': {
                'period_id': (
                    cap.get('period').pk if hasattr(cap.get('period'), 'pk') else None
                ),
                'period_start': _iso(cap.get('period_start')),
                'period_end': _iso(cap.get('period_end')),
                'period_snapshot': {
                    key: value for key, value in (cap.get('period_snapshot') or {}).items()
                    if key in {
                        'plan', 'split_percentage', 'fixed_fee_cents',
                        'annual_cap_cents', 'fee_after_cap_cents', 'gst_rate',
                        'effective_from', 'effective_to',
                    }
                },
                'cap_date': _iso(cap.get('cap_date')),
                'cap_date_source': cap.get('cap_date_source'),
                'qualifying_date': _iso(cap.get('qualifying_date')),
                'expected_commission_cents': cap.get('expected_commission_cents'),
                'actual_commission_cents': cap.get('actual_commission_cents'),
                'commission_source': cap.get('commission_source'),
                'normal_cents': cap.get('normal_cents'),
                'target_cents': cap.get('target_cents'),
                'target_gst_cents': cap.get('target_gst_cents'),
                'toward_cap_cents': cap.get('toward_cap_cents'),
                'remaining_before_cents': cap.get('remaining_before_cents'),
                'remaining_after_cents': cap.get('remaining_after_cents'),
                'already_charged_cents': cap.get('already_charged_cents'),
                'already_charged_gst_cents': cap.get('already_charged_gst_cents'),
                'deduction_before_gst_cents': cap.get('deduction_before_gst_cents'),
                'deduction_gst_cents': cap.get('deduction_gst_cents'),
                'deduction_with_gst_cents': cap.get('deduction_with_gst_cents'),
                'invoice_before_gst_cents': cap.get('invoice_before_gst_cents'),
                'invoice_gst_cents': cap.get('invoice_gst_cents'),
                'invoice_total_cents': cap.get('invoice_total_cents'),
                'credit_before_gst_cents': cap.get('credit_before_gst_cents'),
                'credit_gst_cents': cap.get('credit_gst_cents'),
                'credit_total_cents': cap.get('credit_total_cents'),
                'dues_requested_cents': cap.get('dues_requested_cents'),
                'dues_applied_cents': cap.get('dues_applied_cents'),
                'dues_shortfall_cents': cap.get('dues_shortfall_cents'),
                'net_before_obligations_cents': cap.get('net_before_obligations_cents'),
                'net_payout_cents': cap.get('net_payout_cents'),
                'obligation_applications': [
                    {
                        'obligation_id': item.get('obligation_id'),
                        'direction': item.get('direction'),
                        'amount_cents': item.get('amount_cents'),
                    }
                    for item in cap.get('obligation_applications') or []
                ],
                'targets': targets,
                'lines': lines,
            },
        })
    categories['cap_calculation'] = {
        'rows': row_snapshots,
        'ledger_entries': ledger_rows,
        'allocations': recon_agents,
    }
    obligations = list(CapObligation.objects.filter(
        agent_id__in=agent_ids or [-1],
    ).order_by('agent_id', 'pk'))
    obligation_ids = [item.pk for item in obligations]
    obligation_rows = [
        {
            'id': item.pk,
            'agent_id': item.agent_id,
            'origin_file_id': item.origin_file_id,
            'origin_payout_id': item.origin_payout_id,
            'cap_period_start': _iso(item.cap_period_start),
            'cap_period_end': _iso(item.cap_period_end),
            'direction': item.direction,
            'principal_cents': item.principal_cents,
            'gst_cents': item.gst_cents,
            'total_cents': item.total_cents,
            'origin_date': _iso(item.origin_date),
            'due_date': _iso(item.due_date),
            'idempotency_key': item.idempotency_key,
        }
        for item in obligations
    ]
    settlement_rows = [
        {
            'id': item.pk,
            'obligation_id': item.obligation_id,
            'amount_cents': item.amount_cents,
            'principal_cents': item.principal_cents,
            'gst_cents': item.gst_cents,
            'settled_on': _iso(item.settled_on),
            'method': item.method,
            'payout_id': item.payout_id,
            'idempotency_key': item.idempotency_key,
        }
        for item in CapObligationSettlement.objects.filter(
            obligation_id__in=obligation_ids or [-1],
        ).order_by('obligation_id', 'pk')
    ]
    categories['obligations'] = {
        'obligations': obligation_rows,
        'settlements': settlement_rows,
        'rows': [
            {
                'agent_id': row['agent'].pk,
                'obligation_applications': [
                    {
                        'obligation_id': item.get('obligation_id'),
                        'direction': item.get('direction'),
                        'amount_cents': item.get('amount_cents'),
                    }
                    for item in row.get('cap_settlement', {}).get('obligation_applications') or []
                ],
            }
            for row in sorted(preview.get('rows', []), key=lambda item: item['agent'].pk)
        ],
    }
    existing_payouts = [
        {
            'id': payout.pk,
            'agent_id': payout.agent_id,
            'kind': payout.kind,
            'payout_date': _iso(payout.payout_date),
            'gross_commission_cents': payout.gross_commission_cents,
            'gst_cents': payout.gst_cents,
            'total_commission_cents': payout.total_commission_cents,
            'office_split_cents': payout.office_split_cents,
            'other_deductions_cents': payout.other_deductions_cents,
            'net_payout_cents': payout.net_payout_cents,
            'payment_method': payout.payment_method,
            'reference': payout.reference,
            'idempotency_key': payout.idempotency_key,
        }
        for payout in AgentPayout.objects.filter(
            file=transaction_file,
        ).order_by('payout_date', 'pk')
    ]
    existing_receipts = [
        {
            'id': receipt.pk,
            'payout_id': receipt.payout_id,
            'agent_id': receipt.agent_id,
            'gross_commission_cents': receipt.gross_commission_cents,
            'gst_cents': receipt.gst_cents,
            'deduction_before_gst_cents': receipt.deduction_before_gst_cents,
            'deduction_gst_cents': receipt.deduction_gst_cents,
            'invoice_total_cents': receipt.invoice_total_cents,
            'credit_total_cents': receipt.credit_total_cents,
            'other_deductions_cents': receipt.other_deductions_cents,
            'net_payout_cents': receipt.net_payout_cents,
            'preview_token': receipt.preview_token,
            'idempotency_key': receipt.idempotency_key,
        }
        for receipt in CapPayoutReceiptForSnapshot(transaction_file)
    ]
    agent_payout_history = [
        {
            'id': payout.pk,
            'agent_id': payout.agent_id,
            'file_id': payout.file_id,
            'kind': payout.kind,
            'payout_date': _iso(payout.payout_date),
            'gross_commission_cents': payout.gross_commission_cents,
            'gst_cents': payout.gst_cents,
            'office_split_cents': payout.office_split_cents,
            'other_deductions_cents': payout.other_deductions_cents,
            'net_payout_cents': payout.net_payout_cents,
            'payment_method': payout.payment_method,
            'reference': payout.reference,
            'idempotency_key': payout.idempotency_key,
        }
        for payout in AgentPayout.objects.filter(
            agent_id__in=agent_ids or [-1],
        ).order_by('agent_id', 'payout_date', 'pk')
    ]
    agent_receipt_history = [
        {
            'id': receipt.pk,
            'file_id': receipt.file_id,
            'agent_id': receipt.agent_id,
            'payout_id': receipt.payout_id,
            'gross_commission_cents': receipt.gross_commission_cents,
            'gst_cents': receipt.gst_cents,
            'deduction_before_gst_cents': receipt.deduction_before_gst_cents,
            'deduction_gst_cents': receipt.deduction_gst_cents,
            'invoice_total_cents': receipt.invoice_total_cents,
            'credit_total_cents': receipt.credit_total_cents,
            'net_payout_cents': receipt.net_payout_cents,
            'preview_token': receipt.preview_token,
            'idempotency_key': receipt.idempotency_key,
        }
        for receipt in CapPayoutReceiptForSnapshot(None, agent_ids=agent_ids)
    ]
    categories['final_payment'] = {
        'required_collection_date': _iso(preview.get('required_collection_date')),
        'prerequisite_status': preview.get('prerequisite_status'),
        'blockers': preview.get('blockers'),
        'can_push': preview.get('can_push'),
        'rows': [
            {
                'agent_id': row['agent'].pk,
                'gross_before_gst_cents': row.get('gross_before_gst_cents'),
                'gst_cents': row.get('gst_cents'),
                'gross_including_gst_cents': row.get('gross_including_gst_cents'),
                'office_split_cents': row.get('office_split_cents'),
                'other_deductions_cents': row.get('other_deductions_cents'),
                'net_payout_cents': row.get('net_payout_cents'),
                'cap_deduction_before_gst_cents': row.get('cap_deduction_before_gst_cents'),
                'cap_deduction_gst_cents': row.get('cap_deduction_gst_cents'),
                'cap_deduction_with_gst_cents': row.get('cap_deduction_with_gst_cents'),
                'invoice_total_cents': row.get('invoice_total_cents'),
                'credit_total_cents': row.get('credit_total_cents'),
            }
            for row in sorted(preview.get('rows', []), key=lambda item: item['agent'].pk)
        ],
        'existing_payouts': existing_payouts,
        'existing_receipts': existing_receipts,
        'agent_payout_history': agent_payout_history,
        'agent_receipt_history': agent_receipt_history,
    }
    categories['configuration'] = {
        'cap_trigger_mode': config.cap_trigger_mode,
        'posting_enabled': config.posting_enabled,
        'policies_configured': config.policies_configured,
        'percentage_base_mode': config.percentage_base_mode,
        'agent_split_meaning': config.agent_split_meaning,
        'gst_in_payable': config.gst_in_payable,
        'side_applicability': config.side_applicability,
        'cap_reset_policy': config.cap_reset_policy,
        'cap_crossing_policy': config.cap_crossing_policy,
        'dual_transaction_count': config.dual_transaction_count,
        'gst_rate': str(config.gst_rate),
        'cap_collection_policy_enabled': bool(config.cap_collection_policy_enabled),
    }
    return categories


def side_agent_lists_for_snapshot(transaction_file, side_name):
    from transactions.services import side_agent_lists
    return side_agent_lists(transaction_file).get(side_name, [])


def CapPayoutReceiptForSnapshot(transaction_file, *, agent_ids=None):
    from agents.models import CapPayoutReceipt
    if transaction_file is None:
        return CapPayoutReceipt.objects.filter(
            agent_id__in=agent_ids or [-1],
        ).order_by('agent_id', 'pk')
    return CapPayoutReceipt.objects.filter(file=transaction_file).order_by('pk')


def _legacy_preview_snapshot(transaction_file, preview):
    """Material snapshot for legacy payout previews (pre-activation mode)."""
    from billing.models import BillingSide
    from transactions.models import (
        AgentPayout, FileAgentAllocation, SplitWaiver,
        TrustFileProfile,
    )
    config = BusinessConfig.get_singleton()
    sides = [
        {
            'side': side.side,
            'agent_id': side.agent_id,
            'commission_mode': side.commission_mode,
            'entered_value': str(side.entered_value) if side.entered_value is not None else None,
            'percentage_base_cents': side.percentage_base_cents,
            'calculation_state': side.calculation_state,
            'commission_amount_cents': side.commission_amount_cents,
            'gst_cents': side.gst_cents,
            'total_cents': side.total_cents,
        }
        for side in BillingSide.objects.filter(file=transaction_file).order_by('side')
    ]
    allocations = [
        {
            'id': item.pk, 'agent_id': item.agent_id, 'side': item.side,
            'allocation_type': item.allocation_type,
            'percentage': str(item.percentage) if item.percentage is not None else None,
            'fixed_amount_cents': item.fixed_amount_cents,
        }
        for item in FileAgentAllocation.objects.filter(file=transaction_file).order_by('pk')
    ]
    waivers = [
        {'id': item.pk, 'agent_id': item.agent_id, 'side': item.side, 'active': bool(item.active)}
        for item in SplitWaiver.objects.filter(file=transaction_file).order_by('pk')
    ]
    profile = TrustFileProfile.objects.filter(file=transaction_file).first()
    collection = preview.get('collection_prerequisites') or {}
    categories = {
        'transaction': {
            'file_id': transaction_file.pk,
            'file_number': transaction_file.file_number,
            'status': transaction_file.status,
            'review_status': transaction_file.review_status,
            'representation': transaction_file.representation,
            'deal_type': transaction_file.deal_type,
            'is_completed': bool(transaction_file.is_completed),
            'condition_removal_date': _iso(transaction_file.condition_removal_date),
            'trust_acceptance_date': _iso(getattr(profile, 'acceptance_date', None)),
            'trust_profile_status': getattr(profile, 'status', ''),
            'created_at': _iso(transaction_file.created_at),
        },
        'commission': {'billing_sides': sides},
        'allocation': {'allocations': allocations, 'waivers': waivers},
        'collection': {
            'blockers': collection.get('blockers') or [],
            'prerequisite_status': collection.get('prerequisite_status', ''),
            'required_collection_date': _iso(preview.get('required_collection_date')),
            'commission_collection': (
                {
                    'expected_cents': (collection.get('commission_collection') or {}).get('expected_cents'),
                    'eligible_received_cents': (collection.get('commission_collection') or {}).get('eligible_received_cents'),
                    'other_receipts_cents': (collection.get('commission_collection') or {}).get('other_receipts_cents'),
                    'outstanding_cents': (collection.get('commission_collection') or {}).get('outstanding_cents'),
                    'collection_date': _iso((collection.get('commission_collection') or {}).get('collection_date')),
                    'status': (collection.get('commission_collection') or {}).get('status'),
                }
                if collection.get('commission_collection') else None
            ),
        },
        'cap_plan': {},
        'cap_calculation': {},
        'obligations': {},
        'final_payment': {
            'required_collection_date': _iso(preview.get('required_collection_date')),
            'prerequisite_status': preview.get('prerequisite_status'),
            'blockers': preview.get('blockers') or [],
            'can_push': preview.get('can_push'),
            'rows': [
                {
                    'agent_id': row['agent'].pk,
                    'sides_label': row.get('sides_label'),
                    'gross_before_gst_cents': row.get('gross_before_gst_cents'),
                    'gst_cents': row.get('gst_cents'),
                    'gross_including_gst_cents': row.get('gross_including_gst_cents'),
                    'office_split_cents': row.get('office_split_cents'),
                    'other_deductions_cents': row.get('other_deductions_cents'),
                    'net_payout_cents': row.get('net_payout_cents'),
                }
                for row in sorted(preview.get('rows', []), key=lambda item: item['agent'].pk)
            ],
            'existing_payouts': [
                {
                    'id': payout.pk, 'agent_id': payout.agent_id, 'kind': payout.kind,
                    'payout_date': _iso(payout.payout_date),
                    'gross_commission_cents': payout.gross_commission_cents,
                    'gst_cents': payout.gst_cents,
                    'total_commission_cents': payout.total_commission_cents,
                    'office_split_cents': payout.office_split_cents,
                    'other_deductions_cents': payout.other_deductions_cents,
                    'net_payout_cents': payout.net_payout_cents,
                    'payment_method': payout.payment_method,
                    'reference': payout.reference,
                    'idempotency_key': payout.idempotency_key,
                }
                for payout in AgentPayout.objects.filter(file=transaction_file).order_by(
                    'payout_date', 'pk',
                )
            ],
        },
        'configuration': {
            'cap_trigger_mode': config.cap_trigger_mode,
            'posting_enabled': config.posting_enabled,
            'policies_configured': config.policies_configured,
            'percentage_base_mode': config.percentage_base_mode,
            'agent_split_meaning': config.agent_split_meaning,
            'gst_in_payable': config.gst_in_payable,
            'side_applicability': config.side_applicability,
            'cap_reset_policy': config.cap_reset_policy,
            'cap_crossing_policy': config.cap_crossing_policy,
            'dual_transaction_count': config.dual_transaction_count,
            'gst_rate': str(config.gst_rate),
        },
    }
    return categories


def _preview_snapshot_and_digests(transaction_file, preview):
    if preview.get('cap_spec_mode'):
        categories = _preview_snapshot(transaction_file, preview)
    else:
        categories = _legacy_preview_snapshot(transaction_file, preview)
    digests = {
        key: _digest(value) for key, value in sorted(categories.items())
    }
    fingerprint = _digest({'categories': digests})
    return categories, digests, fingerprint


def _issue_preview_token(transaction_file, preview, *, actor=None,
                         issued_at=None, expires_in_seconds=None):
    now = issued_at or timezone.now()
    ttl = (
        int(expires_in_seconds) if expires_in_seconds is not None
        else _preview_ttl_seconds()
    )
    payload = {
        'v': 2,
        'admin_id': getattr(actor, 'pk', None),
        'file_id': transaction_file.pk,
        'fingerprint': preview['preview_fingerprint'],
        'categories': preview['preview_categories'],
        'jti': secrets.token_hex(16),
        'iat': now.isoformat(),
        'exp': (now + timedelta(seconds=ttl)).isoformat(),
        'mode': BusinessConfig.get_singleton().cap_trigger_mode,
        'spec': bool(preview.get('cap_spec_mode')),
    }
    token = signing.dumps(payload, salt=PREVIEW_CONFIRM_SALT, compress=True)
    preview['preview_token'] = token
    preview['preview_issued_at'] = now
    preview['preview_expires_at'] = now + timedelta(seconds=ttl)
    preview['preview_confirmation_jti'] = payload['jti']
    preview['preview_payload'] = payload
    return token


def _stale_preview_message(changed_labels):
    base = (
        'The payout information has changed since your last review. '
        'Please review the updated commission breakdown before confirming payment.'
    )
    if changed_labels:
        return base + ' Changed: ' + ' '.join(changed_labels)
    return base


def verify_preview_confirmation(preview, token, *, actor, transaction_file):
    """Authoritatively validate a signed, unexpired, current preview token."""
    raw = '' if token is None else str(token).strip()
    if not raw:
        raise PreviewConfirmationError(
            'missing',
            'Open and review the payout preview before confirming payment. '
            'A valid current preview confirmation is required.',
        )
    try:
        payload = signing.loads(raw, salt=PREVIEW_CONFIRM_SALT)
    except BadSignature:
        raise PreviewConfirmationError(
            'invalid',
            'This payout preview confirmation is invalid. Reopen the payout '
            'preview and review the updated commission breakdown before confirming.',
        )
    except Exception:
        raise PreviewConfirmationError(
            'invalid',
            'This payout preview confirmation is invalid. Reopen the payout '
            'preview and review the updated commission breakdown before confirming.',
        )
    if not isinstance(payload, dict) or payload.get('v') != 2:
        raise PreviewConfirmationError(
            'invalid',
            'This payout preview confirmation is invalid. Reopen the payout '
            'preview and review the updated commission breakdown before confirming.',
        )
    actor_id = getattr(actor, 'pk', None)
    if payload.get('admin_id') != actor_id:
        raise PreviewConfirmationError(
            'wrong_admin',
            'This payout preview confirmation belongs to another administrator. '
            'Reopen the payout preview and confirm payment yourself.',
        )
    if payload.get('file_id') != transaction_file.pk:
        raise PreviewConfirmationError(
            'wrong_file',
            'This payout preview confirmation belongs to another transaction file. '
            'Reopen this file\'s payout preview before confirming.',
        )
    exp_value = payload.get('exp')
    try:
        from datetime import datetime
        expires_at = datetime.fromisoformat(exp_value) if exp_value else None
    except (TypeError, ValueError):
        expires_at = None
    if expires_at is None or timezone.is_naive(expires_at):
        raise PreviewConfirmationError(
            'invalid',
            'This payout preview confirmation is invalid. Reopen the payout '
            'preview and review the updated commission breakdown before confirming.',
        )
    if timezone.now() >= expires_at:
        raise PreviewConfirmationError(
            'expired',
            'This payout preview confirmation has expired. Review the current '
            'payout breakdown and confirm again.',
        )
    current_mode = BusinessConfig.get_singleton().cap_trigger_mode
    if payload.get('mode') != current_mode or bool(payload.get('spec')) != bool(preview.get('cap_spec_mode')):
        raise PreviewConfirmationError(
            'stale',
            _stale_preview_message(['Financial configuration changed.']),
            changed_categories=['configuration'],
        )
    if payload.get('fingerprint') != preview.get('preview_fingerprint'):
        old_categories = payload.get('categories') or {}
        current_categories = preview.get('preview_categories') or {}
        labels = _preview_category_labels()
        changed = [
            key for key in sorted(set(old_categories) | set(current_categories))
            if old_categories.get(key) != current_categories.get(key)
        ]
        changed_labels = [labels.get(key, f'{key} changed.') for key in changed]
        raise PreviewConfirmationError(
            'stale',
            _stale_preview_message(changed_labels),
            changed_categories=changed,
        )
    return payload


def _attach_preview_confirmation(transaction_file, preview, actor=None):
    categories, digests, fingerprint = _preview_snapshot_and_digests(
        transaction_file, preview,
    )
    preview['preview_snapshot'] = categories
    preview['preview_categories'] = digests
    preview['preview_fingerprint'] = fingerprint
    _issue_preview_token(transaction_file, preview, actor=actor)
    return preview


def _cap_preview_token(preview):
    """Backward-compatible deterministic fingerprint helper."""
    if preview.get('preview_fingerprint'):
        return preview['preview_fingerprint']
    transaction_file = preview.get('file')
    if transaction_file is None:
        return ''
    categories, _digests, fingerprint = _preview_snapshot_and_digests(
        transaction_file, preview,
    )
    return fingerprint


def _cap_spec_payout_push_preview(transaction_file, *, actor=None):
    from agents.models import CapPayoutReceipt
    from agents.reconciliation import commission_reconciliation
    from billing.services import (
        billing_completion_messages, billing_sides_summary, billing_totals_summary,
    )
    from transactions.services import side_agent_lists

    sides_summary = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides_summary)
    plan = agent_allocations_plan(transaction_file)
    reconciliation = commission_reconciliation(transaction_file, sides=sides_summary)
    blockers = []
    if transaction_file.review_status != 'approved':
        blockers.append('File review must be approved before recording a payout.')
    if transaction_file.status not in {'active', 'sold'}:
        blockers.append('Finalize the file for billing before recording a payout.')
    if transaction_file.status in {'void', 'cancelled'}:
        blockers.append('Voided or cancelled files cannot receive a payout push.')
    blockers.extend(billing_completion_messages(transaction_file, totals))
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
    for blocker in reconciliation.get('blockers') or []:
        if blocker not in blockers:
            blockers.append(blocker)
    collection = dict(reconciliation.get('collection_prerequisites') or {})
    collection['reconciliation'] = reconciliation
    collection['required_collection_date'] = reconciliation.get('required_collection_date')
    collection['blockers'] = list(reconciliation.get('collection_blockers') or [])
    collection['prerequisite_status'] = (
        reconciliation.get('prerequisite_status')
        or collection.get('prerequisite_status')
        or ''
    )
    collection['required_collection_cents'] = reconciliation.get('required_collection_cents')
    collection['confirmed_collection_cents'] = reconciliation.get('confirmed_collection_cents')
    collection['outstanding_collection_cents'] = reconciliation.get('outstanding_collection_cents')
    collection['overcollection_cents'] = reconciliation.get('overcollection_cents')
    collection['eligible_collection_sources'] = reconciliation.get(
        'eligible_collection_sources', []
    )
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
        'required_collection_date': reconciliation.get('required_collection_date'),
        'prerequisite_status': collection['prerequisite_status'],
        'reconciliation': reconciliation,
        'cap_spec_mode': True,
    }
    _attach_preview_confirmation(transaction_file, preview, actor=actor)
    return preview


def payout_push_preview(transaction_file, *, actor=None):
    """Preview payout breakdown for every represented agent before Push.

    In activated cap-spec mode this uses the canonical engine rows; otherwise
    the established legacy calculator remains untouched.
    """
    from agents.cap_engine import cap_spec_enabled
    from transactions.models import TransactionFile
    if getattr(transaction_file, 'pk', None):
        fresh = TransactionFile.objects.filter(pk=transaction_file.pk).first()
        if fresh is not None:
            transaction_file = fresh
    if cap_spec_enabled():
        return _cap_spec_payout_push_preview(transaction_file, actor=actor)
    return _legacy_payout_push_preview(transaction_file, actor=actor)


def _legacy_payout_push_preview(transaction_file, *, actor=None):
    """Legacy preview payout breakdown for every represented agent before Push."""
    from billing.services import (
        billing_completion_messages, billing_sides_summary, billing_totals_summary,
        office_breakdowns, represented_sides,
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
    blockers.extend(billing_completion_messages(transaction_file, totals))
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
    breakdowns = office_breakdowns(transaction_file)
    deductions_by_agent = {
        breakdown['agent'].pk: breakdown.get('deduction_cents', 0) or 0
        for breakdown in breakdowns
    }
    existing_primary_by_agent = {}
    for breakdown in breakdowns:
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
        # Use the same per-file calculation as Billing, including the cap
        # position before this file and any side-specific split waivers.
        office_split = min(total_total, breakdown['office_split_cents'])
        net_after_split = total_total - office_split
        cap_status = breakdown['cap_status']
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
                transaction_file, agent, item['gross_before_gst_cents'], item['gst_cents'],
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
        # Apply an explicitly saved monthly-due deduction once per agent,
        # including co-agent allocation rows that were not primary rows.
        if row['agent'].pk not in existing_primary_by_agent:
            deduction_cents = deductions_by_agent.get(row['agent'].pk, 0)
            if deduction_cents:
                row['other_deductions_cents'] = (
                    row.get('other_deductions_cents', 0) + deduction_cents
                )
                row['net_payout_cents'] = max(
                    0, row.get('net_payout_cents', 0) - deduction_cents,
                )
        posted = [
            payout for payout in existing_payouts
            if payout.agent_id == row['agent'].pk
        ]
        row['posted_payout_cents'] = sum(
            payout.net_payout_cents for payout in posted
            if payout.kind in {'payout', 'adjustment'}
        )
        row['has_posted_payout'] = any(p.kind == 'payout' for p in posted)
    preview = {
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
        'cap_spec_mode': False,
    }
    _attach_preview_confirmation(transaction_file, preview, actor=actor)
    return preview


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
        'rows': list(payouts),
        'receipts': receipts,
        'preview': preview,
    }


def _posted_payouts_for_file(transaction_file):
    from transactions.models import AgentPayout
    return list(
        AgentPayout.objects.filter(
            file=transaction_file, kind='payout',
        ).select_related('agent').order_by('payout_date', 'agent_id', 'pk')
    )


def _request_payment_matches(payouts, *, payout_date, payment_method, reference):
    if not payouts:
        return False
    expected_method = payment_method or 'e_transfer'
    expected_reference = (reference or '').strip()
    return all(
        payout.payout_date == payout_date
        and (payout.payment_method or 'e_transfer') == expected_method
        and (payout.reference or '').strip() == expected_reference
        for payout in payouts
    )


def _replay_or_conflict_payout(transaction_file, *, payout_date, payment_method,
                               reference):
    """Return matching committed payouts for an identical retry, else raise."""
    existing = _posted_payouts_for_file(transaction_file)
    if not existing:
        return None
    if _request_payment_matches(
        existing, payout_date=payout_date, payment_method=payment_method,
        reference=reference,
    ):
        return existing
    if any(payout.payout_date != payout_date for payout in existing):
        raise ValueError(
            'A payout has already been pushed for this file on another date. '
            'Use an audited payout correction/adjustment instead of rewriting it.'
        )
    raise ValueError(
        'A payout has already been pushed for this file with different payment '
        'details (method or reference). Use an audited payout correction/adjustment '
        'instead of rewriting it.'
    )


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
    replay = _replay_or_conflict_payout(
        transaction_file, payout_date=payout_date,
        payment_method=payment_method, reference=reference,
    )
    if replay is not None:
        return _existing_payout_result(transaction_file, replay)
    _require_broker_payout_approval(transaction_file)
    from transactions.models import TransactionFile
    with transaction.atomic():
        # SQLite serializes writes through this first UPDATE; PostgreSQL also
        # locks the file row for the outer transaction.
        TransactionFile.objects.filter(pk=transaction_file.pk).update(
            updated_at=timezone.now(),
        )
        transaction_file.refresh_from_db()
        replay = _replay_or_conflict_payout(
            transaction_file, payout_date=payout_date,
            payment_method=payment_method, reference=reference,
        )
        if replay is not None:
            return _existing_payout_result(transaction_file, replay)
        _require_broker_payout_approval(transaction_file)
        preview_initial = payout_push_preview(transaction_file)
        if preview_initial['blockers']:
            raise ValueError(' '.join(preview_initial['blockers']))
        if not preview_initial['rows']:
            raise ValueError('There is no agent payout breakdown to record.')
        # Deterministic locks across all affected agent/period scopes.
        agent_ids = sorted({row['agent'].pk for row in preview_initial['rows']})
        from agents.models import CapObligation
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
        # Mandatory signed preview confirmation bound to admin, file, current
        # financial snapshot and expiry. Revalidated inside this transaction.
        confirmation = verify_preview_confirmation(
            preview, preview_token, actor=actor, transaction_file=transaction_file,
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
            preview_fingerprint = (preview.get('preview_fingerprint') or '')[:64]
            receipt_data = {
                'preview_fingerprint': preview_fingerprint,
                'confirmation_jti': confirmation.get('jti'),
                'confirmation_expires_at': confirmation.get('exp'),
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
                'reconciliation': _cap_json_safe({
                    'saved_billing_commission_cents': preview.get('reconciliation', {}).get('saved_billing_commission_cents'),
                    'effective_commission_cents': preview.get('reconciliation', {}).get('effective_commission_cents'),
                    'effective_gst_cents': preview.get('reconciliation', {}).get('effective_gst_cents'),
                    'required_collection_cents': preview.get('reconciliation', {}).get('required_collection_cents'),
                    'confirmed_collection_cents': preview.get('reconciliation', {}).get('confirmed_collection_cents'),
                    'outstanding_collection_cents': preview.get('reconciliation', {}).get('outstanding_collection_cents'),
                    'overcollection_cents': preview.get('reconciliation', {}).get('overcollection_cents'),
                }),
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
                preview_token=preview_fingerprint,
                receipt_data=_cap_json_safe(receipt_data),
                idempotency_key=f'cap-receipt:{payout.idempotency_key}',
                created_by=actor,
            )
            created_receipts.append(receipt)
        from transactions.services import create_agent_payout_notification
        for payout in created_payouts:
            create_agent_payout_notification(payout)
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


def _require_broker_payout_approval(transaction_file):
    """Server-side Broker Review Done gate for the exact current payout figures."""
    from transactions.deal_sheet import payout_approval_state
    state = payout_approval_state(transaction_file)
    if state['stale']:
        raise ValueError(
            'Broker Review Done is stale because the payout figures changed. '
            'The Broker must review and approve the current figures again before recording a payout.'
        )
    if not state['approved']:
        raise ValueError(
            'Broker Review Done must be set to Yes for the current payout figures '
            'before recording a payout. Only the Broker can set approval.'
        )
    return state


@transaction.atomic
def plan_file_payout(transaction_file, *, actor, payout_date, preview_token):
    """Save only an expected date. Posting remains an explicit, separate action."""
    from transactions.models import TransactionFile

    _require_admin(actor)
    file = TransactionFile.objects.select_for_update().get(pk=transaction_file.pk)
    if not payout_date or payout_date <= timezone.localdate():
        raise ValueError('Choose a future date to plan a payout.')
    if file.is_completed or file.agent_payouts.exists():
        raise ValueError('This file has already been paid or closed.')
    _require_broker_payout_approval(file)
    preview = payout_push_preview(file)
    if not preview['can_push']:
        raise ValueError('Resolve the payout blockers before setting a date.')
    verify_preview_confirmation(preview, preview_token, actor=actor, transaction_file=file)
    if file.payout_date != payout_date:
        file.payout_date = payout_date
        file.save(update_fields=['payout_date'])
        AuditLog.record(actor, 'Payout date planned', 'TransactionFile', file.pk,
                        f'Expected {payout_date}. No payment recorded.')


def push_file_payout(transaction_file, *, actor, payout_date, payment_method='e_transfer',
                     reference='', notes='', confirmed=False, preview_token=None):
    """Create immutable payout settlement from an explicit office confirmation.

    In activated cap-spec mode one outer atomic transaction settles all
    participants' payouts, cap ledger lines, invoices/credits and receipts.
    Legacy mode preserves its established calculation but requires the same
    signed current preview confirmation.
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
        confirmed=confirmed, preview_token=preview_token,
    )


def _legacy_push_file_payout(transaction_file, *, actor, payout_date,
                             payment_method='e_transfer', reference='',
                             notes='', confirmed=False, preview_token=None):
    """Create immutable AgentPayout rows from an explicit office confirmation.

    No bank transfer, cheque, trust entry or TrustPayout is created. Repeated
    identical submissions return the original posted result; stale preview
    confirmation is rejected and corrections remain separate audits.
    """
    from transactions.models import AgentPayout

    _require_admin(actor)
    if not confirmed:
        raise ValueError('Confirm the payout details before recording the push.')
    if payout_date is None:
        raise ValueError('Enter the actual payout date.')
    if payout_date > timezone.localdate():
        raise ValueError('The payout date cannot be in the future.')
    replay = _replay_or_conflict_payout(
        transaction_file, payout_date=payout_date,
        payment_method=payment_method, reference=reference,
    )
    if replay is not None:
        return _existing_payout_result(transaction_file, replay)
    _require_broker_payout_approval(transaction_file)
    key_base = f'payout-push:{transaction_file.pk}:{payout_date.isoformat()}'
    created = []
    with transaction.atomic():
        # Serialize concurrent push attempts on SQLite via a write update.
        from transactions.models import TransactionFile
        TransactionFile.objects.filter(pk=transaction_file.pk).update(
            updated_at=timezone.now(),
        )
        transaction_file.refresh_from_db()
        replay = _replay_or_conflict_payout(
            transaction_file, payout_date=payout_date,
            payment_method=payment_method, reference=reference,
        )
        if replay is not None:
            return _existing_payout_result(transaction_file, replay)
        _require_broker_payout_approval(transaction_file)
        preview = payout_push_preview(transaction_file)
        if preview['blockers']:
            raise ValueError(' '.join(preview['blockers']))
        if not preview['rows']:
            raise ValueError('There is no agent payout breakdown to record.')
        verify_preview_confirmation(
            preview, preview_token, actor=actor, transaction_file=transaction_file,
        )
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
        from transactions.services import create_agent_payout_notification
        for payout in created:
            create_agent_payout_notification(payout)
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
    from transactions.services import unresolved_file_conditions
    if unresolved_file_conditions(transaction_file).exists():
        raise ValueError(
            'Record the actual removal date for every condition before finalizing for billing.'
        )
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
            'billing opened. Previous status: Pending → Finalized. '
            'No cap/trust/payment posting was created automatically.',
        )
    return {'already_finalized': False, 'file': transaction_file}


# -- completion workflow --------------------------------------------------

def pending_bank_clearance(file):
    """Posted entries still awaiting the bank, excluding voids and both sides of a reversal."""
    pending = []
    for kind, rows in (('deposit', file.trust_deposits), ('balance', file.trust_balance_payments)):
        credits = rows.filter(
            is_void=False, date_cleared__isnull=True, date_deposited__isnull=False,
            reverses_payout__isnull=True, reversal_payout__isnull=True,
        )
        pending.extend((kind, row) for row in credits if row.is_posted)
    payments = file.trust_payouts.filter(
        is_void=False, date_cleared__isnull=True, date_paid__isnull=False,
        reversed_by_deposit__isnull=True, reversed_by_balance__isnull=True,
    )
    pending.extend(('payout', row) for row in payments if row.is_posted and not row.is_credit_reversal)
    return pending


def file_completion_blockers(transaction_file):
    """Actionable checklist explaining why a file cannot be Completed/100%."""
    from billing.services import (
        billing_completion_messages, billing_sides_summary, billing_totals_summary,
    )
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
    if not totals['complete']:
        blockers.extend(billing_completion_messages(transaction_file, totals))
    elif totals['total_cents'] <= 0:
        blockers.append('Enter a commission amount before completing the file.')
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
    if pending_bank_clearance(transaction_file):
        blockers.append('Record bank clearance for all outstanding entries in Trust before closing.')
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
    collection_summary = buyer_commission_collection_summary(transaction_file)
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
    from transactions.models import AgentFileAction, TransactionFile, TrustFileProfile

    _require_admin(actor)
    with transaction.atomic():
        transaction_file.refresh_from_db(from_queryset=TransactionFile.objects.select_for_update())
        if transaction_file.is_completed:
            return transaction_file
        blockers = file_completion_blockers(transaction_file)
        if blockers:
            raise ValueError(' '.join(blockers))
        now = timezone.now()
        close_day = timezone.localdate(now)
        previous_close_date = transaction_file.close_date
        transaction_file.completed_at = now
        transaction_file.completed_by = actor
        # The report close date always follows the Close Today action.
        transaction_file.close_date = close_day
        transaction_file.save(update_fields=[
            'completed_at', 'completed_by', 'close_date', 'updated_at',
        ])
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
        close_note = ''
        if previous_close_date != close_day:
            close_note = (
                f' Close date {close_day.isoformat()}'
                + (f' (was {previous_close_date.isoformat()}).' if previous_close_date else '.')
            )
        AuditLog.record(
            actor, 'File completed', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} marked Completed / 100%. Financial editing locked.'
            + close_note,
        )
    return transaction_file


def reopen_file_completion(transaction_file, *, actor, reason, target_status=None):
    _require_admin(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for reopening the completed file.')
    if not transaction_file.is_completed:
        raise ValueError('This file is not marked completed.')
    if target_status and target_status not in {'active', 'pending'}:
        raise ValueError('Choose to reopen the file to Finalized or Pending.')
    from transactions.models import TrustFileProfile
    with transaction.atomic():
        previous_status = transaction_file.status
        if target_status:
            transaction_file.status = target_status
            transaction_file.status_changed_at = timezone.now()
            transaction_file.status_changed_by = actor
        if transaction_file.status == 'pending' and transaction_file.pending_date is None:
            transaction_file.pending_date = timezone.localdate()
        transaction_file.completed_at = None
        transaction_file.completed_by = None
        transaction_file.save(update_fields=[
            'status', 'status_changed_at', 'status_changed_by', 'pending_date',
            'completed_at', 'completed_by', 'updated_at',
        ])
        profile = TrustFileProfile.objects.filter(file=transaction_file).first()
        if profile is not None and profile.status == 'closed':
            profile.status = 'open'
            profile.updated_by = actor
            profile.save(update_fields=['status', 'updated_by', 'updated_at'])
            AuditLog.record(
                actor, 'Trust file reopened', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number}: trust ledger reopened with completion. Reason: {reason}',
            )
        status_note = (
            f' Status: {previous_status} -> {target_status}.'
            if target_status and target_status != previous_status else ''
        )
        AuditLog.record(
            actor, 'File completion reopened', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number}: completion reopened.{status_note} Reason: {reason}',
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
