"""Financial calculations — Decimal only, server-side, exact cents.

Browser previews never authorise these values. Draft viewing/saving has no
cap side effects. Posting is blocked until every unresolved policy in
BusinessConfig has been explicitly configured.
"""
import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import DecimalValidator
from django.db import IntegrityError, transaction
from django.db.models import F

from agents.models import (
    AgentCommissionRecord, AgentProfile, CapContribution, FileCapPosting,
)
from agents.services import (
    cap_snapshot, effective_cap_accumulated, ensure_cap_period,
    sync_commission_record,
)
from billing.models import BillingSide, FileMonthlyDueDeduction
from contacts.models import FileContact
from core.money import (
    apply_percentage, format_cad_cents, from_cents, round_money, to_cents,
)
from core.models import AuditLog, BusinessConfig
from transactions.services import side_agents

GST_RATE = Decimal('0.05')
BROKERAGE_NAME = 'CB Elite'


def cap_spec_mode() -> bool:
    from agents.cap_engine import cap_spec_enabled
    return cap_spec_enabled()


def _spec_office_breakdown_summary(transaction_file, sides=None, agent=None):
    """Live cap-spec forecast breakdown for one represented agent.

    Read-only: billing saves/previews never post cap ledger entries.  The
    payout Push settles the authoritative calculation against posted history.
    """
    from agents.cap_engine import (
        effective_commission_amounts, preview_cap_deal_for_file,
        strict_plan_for_date, get_deal_share,
    )
    from agents.models import CapDealOverride

    mapping = agent_sides(transaction_file)
    if agent is None:
        if transaction_file.agent in mapping:
            agent = transaction_file.agent
        elif mapping:
            agent = next(iter(mapping))
        else:
            agent = transaction_file.agent
        represented = set(mapping.get(agent, [])) or represented_sides(transaction_file)
    else:
        represented = set(mapping.get(agent, []))
    preview = preview_cap_deal_for_file(
        transaction_file, agent, sides=sides if sides is not None else None,
    )
    share = preview['share']
    period = preview.get('period')
    period_snapshot = preview.get('period_snapshot') or {}
    plan = (
        _value_from_period(period, 'plan')
        or period_snapshot.get('plan')
        or agent.plan
    )
    split_percentage = (
        _value_from_period(period, 'split_percentage')
        if _value_from_period(period, 'split_percentage') is not None
        else (Decimal(period_snapshot['split_percentage'])
              if period_snapshot.get('split_percentage') is not None
              else agent.split_percentage)
    )
    fixed_fee_cents = int(
        _value_from_period(period, 'fixed_fee_cents')
        if _value_from_period(period, 'fixed_fee_cents') is not None
        else (period_snapshot.get('fixed_fee_cents')
              if period_snapshot.get('fixed_fee_cents') is not None
              else agent.fixed_fee_cents)
    )
    annual_cap_cents = int(
        _value_from_period(period, 'annual_cap_cents')
        if _value_from_period(period, 'annual_cap_cents') is not None
        else (period_snapshot.get('annual_cap_cents')
              if period_snapshot.get('annual_cap_cents') is not None
              else agent.annual_cap_cents)
    )
    fee_after_cap_cents = int(
        _value_from_period(period, 'fee_after_cap_cents')
        if _value_from_period(period, 'fee_after_cap_cents') is not None
        else (period_snapshot.get('fee_after_cap_cents')
              if period_snapshot.get('fee_after_cap_cents') is not None
              else agent.fee_after_cap_cents)
    )
    gst_rate = (
        _value_from_period(period, 'gst_rate')
        if _value_from_period(period, 'gst_rate') is not None
        else (Decimal(period_snapshot['gst_rate'])
              if period_snapshot.get('gst_rate') else BusinessConfig.get_singleton().gst_rate)
    )
    complete = bool(share['complete'])
    gross_before = share['gross_before_gst_cents'] or 0
    commission_gst = share['gst_cents'] or 0
    commission_total = share['total_cents'] or 0
    target_row = preview.get('target_row')
    # If a confirmed actual/expected override changes the commission basis,
    # the displayed gross/GST/net use the same canonical effective basis as
    # the authoritative payout preview and reconciliation service.
    if complete:
        override = CapDealOverride.objects.filter(
            file=transaction_file, agent=agent,
        ).first()
        effective = effective_commission_amounts(
            share, override, period if period is not None else None,
        )
        if effective.get('gross_cents') is not None:
            gross_before = int(effective['gross_cents'])
            commission_gst = int(effective['gst_cents'])
            commission_total = int(effective['total_cents'])
    target_cents = int((target_row or {}).get('target_cents') or 0)
    target_gst_cents = int((target_row or {}).get('gst_cents') or 0)
    cap_deduction_total = target_cents + target_gst_cents
    if not complete and not target_row:
        gross_before = 0
        commission_gst = 0
        commission_total = 0
        target_cents = 0
        target_gst_cents = 0
        cap_deduction_total = 0
    final_pay_cents = commission_total - cap_deduction_total
    deduction = monthly_due_deduction_for(transaction_file, agent)
    deduction_cents = deduction.amount_cents if deduction else 0
    net_pay_cents = final_pay_cents - deduction_cents
    if sorted(represented) == ['buyer', 'seller']:
        sides_label = 'both Buyer and Seller sides'
    elif represented:
        sides_label = f'{next(iter(represented)).capitalize()} side'
    else:
        sides_label = 'no represented side'
    blockers = list(preview.get('blockers') or [])
    warnings = list(preview.get('warnings') or [])
    posted = bool(preview.get('posted'))
    target = preview.get('target_cents')
    gst_charge = preview.get('gst_cents')
    pending_correction_cents = (
        (int(target or 0) + int(gst_charge or 0)) - int(preview.get('posted_amount_cents') or 0)
        if posted and target is not None else 0
    )
    classification = (
        'Posted settlement' if posted and pending_correction_cents == 0
        else ('Posted — adjustment pending' if posted else 'Forecast — not posted')
    )
    if period is None:
        plan_label = 'No coverage'
    elif plan == 'fixed':
        plan_label = 'Fixed plan'
    else:
        plan_label = 'Split plan'
    missing_fields = []
    if not complete:
        if share.get('incomplete_sides'):
            missing_fields.append(
                'Billing figures incomplete for: '
                + ', '.join(share['incomplete_sides'])
            )
        missing_fields.extend(share.get('allocation_errors') or [])
    if preview.get('qualifying_date') is None:
        missing_fields.append(
            'Qualifying date/source missing — enter in Billing → Cap deal details '
            'or the Trust profile.'
        )
    remaining_after = preview.get('remaining_after_cents')
    return {
        'agent': agent,
        'plan': plan,
        'plan_label': plan_label,
        'split_percentage': split_percentage,
        'fixed_fee_cents': fixed_fee_cents,
        'annual_cap_cents': annual_cap_cents,
        'fee_after_cap_cents': fee_after_cap_cents,
        'gst_rate': gst_rate,
        'represented_sides': sorted(represented),
        'sides_label': sides_label,
        'sides_used': share.get('used_sides', []),
        'incomplete_sides': share.get('incomplete_sides', []),
        'complete': complete,
        'commission_cents': commission_total,
        'commission_total_cents': commission_total,
        'commission': from_cents(commission_total),
        'office_split_cents': cap_deduction_total,
        'office_split': from_cents(cap_deduction_total),
        'final_pay_cents': final_pay_cents,
        'final_pay': from_cents(final_pay_cents),
        'deduction_cents': deduction_cents,
        'deduction': from_cents(deduction_cents),
        'deduction_comment': deduction.comment if deduction else '',
        'net_pay_cents': net_pay_cents,
        'net_pay': from_cents(net_pay_cents),
        'cap_before_cents': preview.get('remaining_before_cents') or 0,
        'cap_after_cents': preview.get('remaining_after_cents') or 0,
        'cap_before': from_cents(preview.get('remaining_before_cents') or 0),
        'cap_after': from_cents(preview.get('remaining_after_cents') or 0),
        'cap_progress_percent': (
            max(0, min(100, round((annual_cap_cents - remaining_after) / annual_cap_cents * 100, 2)))
            if annual_cap_cents and remaining_after is not None else 0
        ),
        'cap_status': 'spec_forecast',
        'cap_posted': posted,
        'waived_sides': share.get('waived_sides', []),
        'waived_cents': 0,
        'waiver_applied': bool(share.get('waived_sides')),
        'cap_treatment_pending': bool(share.get('waived_sides')),
        'note': (
            'Forecast only until payout settlement. Draft and billing saves never '
            'post cap ledger charges.'
        ),
        # New spec display fields
        'spec_mode': True,
        'classification': classification,
        'qualifying_date': preview.get('qualifying_date'),
        'qualifying_date_source': preview.get('cap_date_source', ''),
        'qualifying_date_source_label': preview.get('date_source_label', ''),
        'expected_commission_cents': share.get('gross_before_gst_cents'),
        'actual_commission_cents': preview.get('actual_commission_cents'),
        'commission_source': preview.get('commission_source', 'missing'),
        'gross_before_gst_cents': share.get('gross_before_gst_cents'),
        'gross_before_gst': from_cents(share.get('gross_before_gst_cents') or 0),
        'commission_gst_cents': share.get('gst_cents'),
        'commission_gst': from_cents(share.get('gst_cents') or 0),
        'remaining_before_cents': preview.get('remaining_before_cents'),
        'normal_cents': preview.get('normal_cents'),
        'target_cents': preview.get('target_cents'),
        'target_gst_cents': preview.get('gst_cents'),
        'toward_cap_cents': preview.get('toward_cap_cents'),
        'remaining_after_cents': preview.get('remaining_after_cents'),
        'posted_amount_cents': preview.get('posted_amount_cents', 0),
        'posted_gst_cents': preview.get('posted_gst_cents', 0),
        'pending_correction_cents': pending_correction_cents,
        'posting_ready': complete and not blockers,
        'blockers': blockers,
        'warnings': warnings,
        'missing_fields': list(dict.fromkeys(missing_fields)),
        'period': period,
        'period_snapshot': period_snapshot,
        'allocation_note': (
            share.get('allocation_summary', '')
            if share.get('allocation_summary') else (
                'Explicit allocation applied' if share.get('allocation_pending') is False
                and share.get('allocation_errors') == [] and complete else ''
            )
        ),
        'allocation_detail': share.get('allocation_summary', ''),
    }


def _value_from_period(period, key):
    if period is None:
        return None
    if isinstance(period, dict):
        return period.get(key)
    return getattr(period, key, None)


def cap_deal_panel_data(transaction_file):
    """Represented agents' current cap forecast + editable override forms."""
    from agents.models import CapDealOverride
    from billing.forms import CapDealOverrideForm

    panels = []
    for breakdown in office_breakdowns(transaction_file):
        agent = breakdown['agent']
        override = CapDealOverride.objects.filter(
            file=transaction_file, agent=agent,
        ).first()
        form = CapDealOverrideForm(instance=override)
        panels.append({
            'agent': agent,
            'preview': breakdown,
            'override': override,
            'form': form,
        })
    return panels


def save_cap_deal_override(transaction_file, agent, *, expected_commission_cents=None,
                           actual_commission_cents=None, qualifying_date=None,
                           qualifying_date_source='', note='', actor=None):
    """Admin-only audited edit of a cap deal's actual/expected inputs/date."""
    from agents.models import CapDealOverride
    from transactions.models import FileAgentAllocation  # noqa: F401 (permission context)
    from transactions.services import side_agent_lists

    if actor is None or getattr(actor, 'role', None) != 'admin':
        raise PermissionError('Only an administrator can update cap deal details.')
    if agent not in [a for agents in side_agent_lists(transaction_file).values() for a in agents]:
        raise ValueError('That agent does not represent a side of this file.')
    if transaction_file.status in {'void', 'cancelled'} or transaction_file.is_completed:
        raise ValueError('This file is locked; reopen completion or use the approved correction workflow.')
    for label, amount in (
        ('Expected commission', expected_commission_cents),
        ('Actual commission', actual_commission_cents),
    ):
        if amount is not None and int(amount) < 0:
            raise ValueError(f'{label} cannot be negative.')
    if qualifying_date and not qualifying_date_source:
        qualifying_date_source = 'admin_confirmed'
    valid_sources = dict(CapDealOverride.SOURCE_CHOICES)
    if qualifying_date_source and qualifying_date_source not in valid_sources:
        raise ValueError('Choose a valid qualifying date source.')
    with transaction.atomic():
        override, created = CapDealOverride.objects.update_or_create(
            file=transaction_file,
            agent=agent,
            defaults={
                'expected_commission_cents': expected_commission_cents,
                'actual_commission_cents': actual_commission_cents,
                'qualifying_date': qualifying_date,
                'qualifying_date_source': qualifying_date_source or '',
                'note': (note or '').strip(),
                'updated_by': actor,
            },
        )
        AuditLog.record(
            actor, 'Cap deal details updated', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} · {agent.full_name}: expected '
            f'{expected_commission_cents if expected_commission_cents is not None else "billing default"} '
            f'cents, actual {actual_commission_cents if actual_commission_cents is not None else "not entered"} '
            f'cents, qualifying date {qualifying_date or "not overridden"} '
            f'({qualifying_date_source or "source unchanged/default"}); '
            'forecast updated only — no ledger posting created.',
        )
    return override, created


def billing_accessible(transaction_file) -> bool:
    """Billing opens only after an admin finalizes the file (status Finalized)."""
    return transaction_file.status == 'active'


def cap_posted_for_agent(transaction_file, agent) -> bool:
    """True when this agent's cap charge for this file has posted."""
    return FileCapPosting.objects.filter(
        file=transaction_file, agent=agent
    ).exists()


def cap_posted(transaction_file) -> bool:
    """True when every represented agent's cap charge for this file posted."""
    mapping = agent_sides(transaction_file)
    if not mapping:
        return transaction_file.cap_posting_done
    return all(
        cap_posted_for_agent(transaction_file, agent) for agent in mapping
    )


def active_split_waivers(transaction_file, agent=None):
    from transactions.models import SplitWaiver
    query = SplitWaiver.objects.filter(file=transaction_file, active=True)
    if agent is not None:
        query = query.filter(agent=agent)
    return set(query.values_list('side', flat=True))


def finalization_cap_contribution(transaction_file, breakdown: dict) -> Decimal:
    """Percentage charge to post when a finalized file is closed.

    Only Split plans accumulate legacy cap charges. In the activated cap-spec
    mode billing/finalization are forecasts and no legacy charge is posted;
    the actual charge is settled on payout Push or collapse. A recorded split
    waiver pauses automatic cap posting because GST/cap treatment is pending.
    """
    if cap_spec_mode():
        return Decimal('0.00')
    agent = breakdown['agent']
    if agent.plan != 'split' or active_split_waivers(transaction_file, agent):
        return Decimal('0.00')
    return from_cents(max(0, breakdown['cap_after_cents'] - breakdown['cap_before_cents']))


def cap_summary(agent: AgentProfile) -> dict:
    return cap_snapshot(agent)


def fixed_commission_result(commission_amount: Decimal) -> dict:
    """Confirmed rule: GST = amount × 5%; Total = amount + GST."""
    amount = round_money(commission_amount)
    gst = round_money(amount * GST_RATE)
    total = round_money(amount + gst)
    return {
        'commission': amount,
        'gst': gst,
        'total': total,
        'commission_cents': to_cents(amount),
        'gst_cents': to_cents(gst),
        'total_cents': to_cents(total),
    }


def calculate_side_values(side: BillingSide, transaction_file) -> dict:
    """Return calculated outputs or a clear incomplete state. No side effects."""
    if side is None or side.entered_value is None:
        return {
            'state': 'empty', 'commission': None, 'gst': None, 'total': None,
            'reason': 'Enter a commission value to calculate this side.',
        }

    entered = Decimal(side.entered_value)
    if side.commission_mode == '$':
        amount = round_money(entered)
    elif side.commission_mode == '%':
        config = BusinessConfig.get_singleton()
        if not config.percentage_base_mode:
            return {
                'state': 'incomplete', 'commission': None, 'gst': None, 'total': None,
                'reason': 'Percentage base is not configured. Ask the administrator to confirm the base before finalising.',
            }
        if config.percentage_base_mode == 'sale_price':
            base = from_cents(transaction_file.sale_price_cents) if transaction_file.sale_price_cents is not None else None
        else:
            base = from_cents(side.percentage_base_cents) if side.percentage_base_cents is not None else None
        if base is None:
            return {
                'state': 'incomplete', 'commission': None, 'gst': None, 'total': None,
                'needs_sale_price': config.percentage_base_mode == 'sale_price',
                'reason': ('Enter the sale price to calculate percentage commission.'
                           if config.percentage_base_mode == 'sale_price'
                           else 'The configured percentage base has no amount entered on this file.'),
            }
        amount = apply_percentage(base, entered)
    else:
        return {
            'state': 'incomplete', 'commission': None, 'gst': None, 'total': None,
            'reason': 'Unknown commission mode.',
        }

    result = fixed_commission_result(amount)
    result.update({'state': 'draft', 'reason': ''})
    return result


def represented_sides(transaction_file) -> set:
    """Sides our brokerage represents on this file.

    Buyer / Seller files represent one side; Dual files (same or different
    agents) represent both sides.
    """
    if transaction_file.representation == 'dual':
        return {'buyer', 'seller'}
    if transaction_file.representation in {'buyer', 'seller'}:
        return {transaction_file.representation}
    return set()


def save_billing_side_draft(instance, file, actor):
    """Store the calculated draft without posting a cap charge or a payout."""
    values = calculate_side_values(instance, file)
    instance.commission_amount_cents = values.get('commission_cents')
    instance.gst_cents = values.get('gst_cents')
    instance.total_cents = values.get('total_cents')
    instance.calculation_state = values['state']
    instance.incomplete_reason = values.get('reason', '')
    instance.updated_by = actor
    instance.save()


def refresh_sale_price_drafts(file, actor):
    if BusinessConfig.get_singleton().percentage_base_mode != 'sale_price':
        return False
    drafts = list(file.billing_sides.filter(commission_mode='%', entered_value__isnull=False))
    if not drafts or not billing_is_draft_state(file):
        return False
    for side in drafts:
        save_billing_side_draft(side, file, actor)
    return True


def buyer_resale_seller_optional(transaction_file) -> bool:
    """Buyer-only Resale files do not require an opposite Seller-side entry."""
    representation = (transaction_file.representation or '').strip()
    deal_type = (transaction_file.deal_type or 'resale').strip()
    return representation == 'buyer' and deal_type == 'resale'


def agent_sides(transaction_file) -> dict:
    """Ordered mapping of each represented agent to the sides they own."""
    mapping = {}
    for side_name in ('buyer', 'seller'):
        if side_name not in represented_sides(transaction_file):
            continue
        agent = side_agents(transaction_file).get(side_name)
        if agent is None:
            continue
        mapping.setdefault(agent, []).append(side_name)
    return mapping


def latest_opposite_brokerage(transaction_file):
    """Most recently attached Opposite Brokerage contact, or None."""
    link = FileContact.objects.filter(
        file=transaction_file, role='opposite_brokerage'
    ).select_related('contact').order_by('-pk').first()
    return link.contact if link else None


def ensure_billing_sides(transaction_file) -> list:
    """Create/backfill side assignment rows without touching saved money.

    Returns the side names whose assignment actually changed. The represented
    side's ``agent`` comes from ``side_agents()`` so a Dual file with two
    different agents assigns the correct agent to each side.
    """
    represented = represented_sides(transaction_file)
    assigned = side_agents(transaction_file)
    opposite_contact = latest_opposite_brokerage(transaction_file)
    changed = []
    for side_name in ('buyer', 'seller'):
        side, _ = BillingSide.objects.get_or_create(
            file=transaction_file, side=side_name, defaults={'commission_mode': '%'},
        )
        updates = {}
        if side_name in represented:
            target = assigned.get(side_name)
            target_id = target.pk if target else None
            if side.agent_id != target_id:
                updates['agent_id'] = target_id
            if side.brokerage_contact_id is not None:
                updates['brokerage_contact'] = None
            if side.brokerage_contact_manual:
                updates['brokerage_contact_manual'] = False
        else:
            if side.agent_id is not None:
                updates['agent_id'] = None
            if not side.brokerage_contact_manual:
                target_id = opposite_contact.pk if opposite_contact else None
                if side.brokerage_contact_id != target_id:
                    updates['brokerage_contact'] = opposite_contact
        if updates:
            BillingSide.objects.filter(pk=side.pk).update(**updates)
            changed.append(side_name)
    return changed


def _side_summary(transaction_file, side, side_name, is_represented, brokerage_contact) -> dict:
    """Build one side's display/calculation entry from a saved or unsaved side."""
    side_agent = side_agents(transaction_file).get(side_name) if is_represented else None
    if is_represented:
        brokerage_name = BROKERAGE_NAME
        agent_name = side_agent.full_name if side_agent else (
            transaction_file.agent.full_name if transaction_file.agent else 'Not assigned'
        )
    elif brokerage_contact:
        brokerage_name = brokerage_contact.company or 'Unknown'
        person = f'{brokerage_contact.first_name} {brokerage_contact.last_name}'.strip()
        agent_name = person or brokerage_contact.company or 'Not entered'
    else:
        brokerage_name = 'Unknown'
        agent_name = 'Not entered'
    values = calculate_side_values(side, transaction_file)
    if (
        side_name == 'seller'
        and not is_represented
        and buyer_resale_seller_optional(transaction_file)
        and values.get('state') == 'empty'
    ):
        values = {**values, 'reason': ''}
    return {
        'side': side,
        'values': values,
        'represented': is_represented,
        'agent': side_agent if is_represented else None,
        'brokerage_contact': brokerage_contact,
        'brokerage_name': brokerage_name,
        'agent_name': agent_name,
        'is_unknown': not is_represented and brokerage_contact is None,
        'has_saved_commission_info': bool(
            side is not None and (
                side.entered_value is not None
                or side.calculation_state == 'draft'
                or side.commission_amount_cents is not None
                or side.gst_cents is not None
                or side.total_cents is not None
            )
        ),
    }


def billing_sides_summary(transaction_file) -> dict:
    """Read-only summary used by both admin and agent file views."""
    represented = represented_sides(transaction_file)
    opposite_contact = latest_opposite_brokerage(transaction_file)
    summary = {}
    for side_name in ('buyer', 'seller'):
        side = BillingSide.objects.filter(file=transaction_file, side=side_name).first()
        is_represented = side_name in represented
        brokerage_contact = None
        if not is_represented:
            brokerage_contact = (
                side.brokerage_contact if side and side.brokerage_contact_manual
                else opposite_contact
            )
        summary[side_name] = _side_summary(
            transaction_file, side, side_name, is_represented, brokerage_contact
        )
    return summary


def commission_input(value, mode):
    """Allow Canadian thousands grouping for fixed amounts in both preview and save."""
    text = str(value or '').strip()
    if mode == '$' and re.fullmatch(r'[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?', text):
        return text.replace(',', '')
    return value


def _clean_preview_decimal(raw, *, max_digits, decimal_places, label):
    """Validate a posted preview number with the same limits as the form."""
    text = (raw or '').strip()
    if not text:
        return None, None
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, f'Enter a valid number for {label}.'
    if not value.is_finite():
        return None, f'Enter a valid number for {label}.'
    try:
        DecimalValidator(max_digits, decimal_places)(value)
    except ValidationError:
        return None, f'Enter a valid number for {label}.'
    return value, None


def billing_preview_sides(transaction_file, post_data) -> dict:
    """Build an unsaved side summary from form values. Server owns the math."""
    represented = represented_sides(transaction_file)
    opposite_contact = latest_opposite_brokerage(transaction_file)
    config = BusinessConfig.objects.filter(pk=1).first()
    summary = {}
    for side_name in ('buyer', 'seller'):
        side = BillingSide(file=transaction_file, side=side_name)
        if side_name == 'seller' and transaction_file.representation == 'seller':
            from billing.forms import BillingSideForm
            saved = transaction_file.billing_sides.filter(side='seller').first()
            form = BillingSideForm(post_data, prefix='seller', file=transaction_file, side='seller',
                                   instance=saved, represented=True)
            side.office_split_rate = saved.office_split_rate if saved else None
            if 'office_split_rate' in form.fields and 'seller-office_split_rate' in post_data:
                form.is_valid()
                side.office_split_rate = form.cleaned_data.get('office_split_rate')
        mode = (post_data.get(f'{side_name}-commission_mode') or '$').strip()
        side.commission_mode = mode if mode in dict(BillingSide.MODE_CHOICES) else '$'
        entered, entered_error = _clean_preview_decimal(
            commission_input(post_data.get(f'{side_name}-entered_value'), mode),
            max_digits=12, decimal_places=3, label='this side',
        )
        side.entered_value = (
            round_money(entered)
            if side.commission_mode == '$' and entered is not None
            else entered
        )
        base, base_error = _clean_preview_decimal(
            post_data.get(f'{side_name}-percentage_base'),
            max_digits=14, decimal_places=2, label='the percentage base',
        )
        side.percentage_base_cents = to_cents(base) if base is not None else None
        is_represented = side_name in represented
        brokerage_contact = None
        if not is_represented:
            brokerage_contact = opposite_contact
            contact_id = post_data.get(f'{side_name}-brokerage_contact')
            if contact_id:
                link = FileContact.objects.filter(
                    file=transaction_file, role='opposite_brokerage', contact_id=contact_id
                ).select_related('contact').first()
                if link:
                    brokerage_contact = link.contact
        entry = _side_summary(
            transaction_file, side, side_name, is_represented, brokerage_contact
        )
        preview_error = entered_error or (
            base_error
            if side.commission_mode == '%' and config and config.percentage_base_mode == 'manual'
            else None
        )
        if preview_error:
            entry['values'] = {
                'state': 'incomplete', 'commission': None, 'gst': None, 'total': None,
                'reason': preview_error,
            }
        summary[side_name] = entry
    return summary


def billing_totals_summary(transaction_file, sides: dict) -> dict:
    """Combined draft totals in exact cents. No posting or cap side effects.

    For New Home transactions only represented sides are required; an
    unrepresented opposite side is included only when a positive saved draft
    commission genuinely exists for it (an applicable outside-brokerage share).
    Buyer-only Resale files likewise do not require the opposite Seller-side
    entry: an empty Seller-side value is treated as zero, while any explicitly
    entered Seller-side value or obligation is still included.
    Seller/Dual/Shay retain the established both-sides calculation.
    Trust deposits apply to Seller and Dual files only. A Buyer file may keep
    a stored deposit, but it is ignored here and the balance rows are hidden.
    """
    represented = represented_sides(transaction_file)
    new_home_workflow = (
        (transaction_file.deal_type or 'resale') == 'new_home'
        and transaction_file.representation in {'buyer', 'seller', 'dual'}
    )
    buyer_resale_seller = buyer_resale_seller_optional(transaction_file)
    commission_cents = 0
    gst_cents = 0
    total_cents = 0
    incomplete_sides = []
    for side_name in ('buyer', 'seller'):
        values = sides.get(side_name, {}).get('values', {})
        state = values.get('state')
        new_home_optional = new_home_workflow and side_name not in represented
        seller_optional = buyer_resale_seller and side_name == 'seller'
        if state == 'draft' and values.get('total_cents') is not None:
            if (
                (new_home_optional or seller_optional)
                and (values.get('total_cents') or 0) <= 0
            ):
                continue
            commission_cents += values.get('commission_cents') or 0
            gst_cents += values.get('gst_cents') or 0
            total_cents += values['total_cents']
        elif not new_home_optional and not (seller_optional and state == 'empty'):
            incomplete_sides.append(side_name)
    deposit_applies = transaction_file.representation in {'seller', 'dual'}
    deposit_cents = (transaction_file.trust_balance_cents or 0) if deposit_applies else 0
    if deposit_applies and transaction_file.pk and transaction_file.trust_deposits.exists():
        from transactions.services import trust_opening_breakdown
        deposit_cents = trust_opening_breakdown(transaction_file)['opening_cents']
    net_cents = total_cents - deposit_cents
    return {
        'commission': from_cents(commission_cents),
        'gst': from_cents(gst_cents),
        'total': from_cents(total_cents),
        'deposit': from_cents(deposit_cents),
        'net': from_cents(net_cents),
        'commission_cents': commission_cents,
        'gst_cents': gst_cents,
        'total_cents': total_cents,
        'deposit_applies': deposit_applies,
        'deposit_cents': deposit_cents,
        'net_cents': net_cents,
        'needs_sale_price': any(
            sides[name]['values'].get('needs_sale_price') for name in incomplete_sides
            if name in sides
        ),
        'incomplete_sides': incomplete_sides,
        'complete': not incomplete_sides,
    }


def billing_is_draft_state(transaction_file, *, payout_summary=None, buyer_summary=None) -> bool:
    """Whether Billing is genuinely in draft state for UI wording.

    Draft wording applies only to an active file with no actual commission
    collection or payout recorded yet. Existing status amounts communicate the
    current state after money has been recorded.
    """
    if transaction_file.status != 'active':
        return False
    from transactions.services import (
        WORKFLOW_BUYER_NEW_HOME, WORKFLOW_BUYER_RESALE,
        buyer_commission_collection_summary, commission_payout_summary,
        transaction_workflow,
    )

    workflow_kind = transaction_workflow(transaction_file)
    if workflow_kind == WORKFLOW_BUYER_RESALE:
        if buyer_summary is None:
            buyer_summary = buyer_commission_collection_summary(transaction_file)
        collected = (
            buyer_summary.get('eligible_received_cents')
            if buyer_summary.get('eligible_received_cents') is not None
            else buyer_summary.get('commission_received_cents')
        ) or 0
        if collected > 0:
            return False
    else:
        if payout_summary is None:
            payout_summary = commission_payout_summary(transaction_file)
        if workflow_kind == WORKFLOW_BUYER_NEW_HOME:
            collected = (
                payout_summary.get('builder_commission_received_cents')
                or payout_summary.get('commission_received_cents')
                or 0
            )
        else:
            collected = payout_summary.get('commission_received_cents') or 0
        if collected > 0 or (payout_summary.get('total_paid_cents') or 0) > 0:
            return False
    if transaction_file.agent_payouts.filter(kind='payout').exists():
        return False
    return True


def financial_action_state(transaction_file) -> dict:
    """Which financial actions are open on a file. One source for UI and checks.

    Billing terms (sides, commission inputs, monthly deduction) change only while
    the file is Finalized. A Sold file keeps its collection actions open until
    the buyer commission is collected, so unfinished obligations are never
    locked. Completed and voided files are locked; cancelled files keep only
    the administrator trust return workflow.
    """
    from transactions.services import buyer_commission_collection_summary

    status = transaction_file.status
    locked = transaction_file.is_completed or status == 'void'
    collection_outstanding = False
    if not locked and status in {'active', 'sold'}:
        summary = buyer_commission_collection_summary(transaction_file)
        collection_outstanding = not summary.get('collection_complete')
    return {
        'locked': locked,
        'billing_terms_open': status == 'active' and not locked,
        'collection_open': collection_outstanding,
    }


def billing_completion_messages(transaction_file, totals) -> list:
    """Actionable reasons a Billing total is incomplete, one per missing side.

    An opposite side with no entered amount is still incomplete, and $0 is the
    explicit answer for "no outside brokerage payable", except that Buyer-only
    Resale files do not require the non-applicable Seller side. Messages name
    only the side that is actually missing.
    """
    if totals.get('complete'):
        return []
    represented = represented_sides(transaction_file)
    messages = []
    for side_name in totals.get('incomplete_sides') or []:
        if side_name in represented:
            messages.append(f'Enter {side_name.title()} commission.')
        else:
            messages.append(
                f'Enter the {side_name.title()}-side outside brokerage amount, '
                'or $0 if none is payable.'
            )
    return messages


def monthly_due_deduction_for(transaction_file, agent):
    """Return this file's monthly due deduction for one agent, if any."""
    if agent is None or agent.pk is None:
        return None
    return FileMonthlyDueDeduction.objects.filter(
        file=transaction_file, agent=agent,
    ).first()


def preview_monthly_due_deduction(breakdown, amount_cents, comment):
    """Apply a proposed deduction to one calculated breakdown, without posting."""
    if amount_cents is None or amount_cents <= 0:
        raise ValidationError('Enter a monthly due deduction greater than zero.')
    if not breakdown['complete']:
        raise ValidationError('Enter this agent\'s billing figures before deducting a monthly due.')
    if amount_cents > breakdown['final_pay_cents']:
        raise ValidationError(
            'The deduction cannot exceed the final pay of '
            f'{format_cad_cents(breakdown["final_pay_cents"])}.'
        )
    net = breakdown['final_pay_cents'] - amount_cents
    breakdown.update(deduction_cents=amount_cents, deduction=from_cents(amount_cents),
                     deduction_comment=(comment or '').strip(), net_pay_cents=net, net_pay=from_cents(net))


def set_monthly_due_deduction(transaction_file, agent, amount_cents, comment, actor=None):
    """Revalidate against saved Billing before changing the agent's deduction."""
    comment = (comment or '').strip()
    breakdown = office_breakdown_summary(transaction_file, agent=agent)
    preview_monthly_due_deduction(breakdown, amount_cents, comment)

    deduction, created = FileMonthlyDueDeduction.objects.update_or_create(
        file=transaction_file, agent=agent,
        defaults={
            'amount_cents': amount_cents,
            'comment': comment,
            'updated_by': actor,
        },
    )
    if created and actor is not None:
        deduction.created_by = actor
        deduction.save(update_fields=['created_by'])

    refresh_file_commission(transaction_file)
    if actor is not None:
        AuditLog.record(
            actor, 'Monthly due deduction recorded', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} — {agent.full_name}: '
            f'{format_cad_cents(amount_cents)} deducted.'
            + (f' {comment}' if comment else ''),
        )
    return deduction


def clear_monthly_due_deduction(transaction_file, agent, actor=None):
    """Remove one agent's monthly due deduction, keeping an audit trail."""
    deduction = monthly_due_deduction_for(transaction_file, agent)
    if deduction is None:
        return False
    amount_cents = deduction.amount_cents
    deduction.delete()
    refresh_file_commission(transaction_file)
    if actor is not None:
        AuditLog.record(
            actor, 'Monthly due deduction removed', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} — {agent.full_name}: '
            f'{format_cad_cents(amount_cents)} deduction removed.',
        )
    return True


def side_completion_reason() -> str:
    config = BusinessConfig.get_singleton()
    if not config.percentage_base_mode:
        return 'Percentage commission base is not configured. Dollar amounts can be calculated; percentage-based totals remain incomplete until the broker confirms the base.'
    return ''


def legacy_cap_position(transaction_file, agent):
    """The current balance already includes this file once Billing has posted."""
    posting = FileCapPosting.objects.filter(file_id=transaction_file.pk, agent=agent).first()
    if posting and posting.cap_before_cents is not None:
        return posting.cap_before_cents, posting
    current = effective_cap_accumulated(agent)
    if not posting:
        return current, None
    # Older postings have no opening snapshot. Exclude this and later postings
    # from the current period without changing any historical ledger row.
    from django.db.models import Sum
    later = FileCapPosting.objects.filter(
        agent=agent, pk__gte=posting.pk,
    ).aggregate(total=Sum('amount_cents'))['total']
    return max(0, current - (later or 0)), posting


def percentage_office_split(agent, accumulated, percentage, gross, total, *, historical):
    """Return the inclusive fee, amount toward cap and cap status, in cents.

    The percentage component alone accrues to the cap. Prior postings used
    an inclusive base and must retain their original split and cap treatment.
    """
    room = max(0, agent.annual_cap_cents - accumulated)
    if not room:
        return agent.fee_after_cap_cents, 0, 'after_cap'
    base = total if historical else gross
    charge = to_cents(apply_percentage(from_cents(base), percentage))
    contribution = min(room, charge)
    gst = 0 if historical else to_cents(round_money(from_cents(contribution) * GST_RATE))
    if charge > room:
        return contribution + gst + agent.fee_after_cap_cents, contribution, 'crossing'
    return contribution + gst, contribution, 'at_cap' if charge == room else 'before_cap'


def office_breakdown_summary(transaction_file, sides: dict = None, agent=None) -> dict:
    """One combined draft breakdown for one represented agent's side(s).

    The opposite side belongs to another brokerage and is excluded. When
    ``agent`` is omitted the file's primary agent is used and every
    represented side is included, preserving the single-agent behaviour.
    A caller may pass unsaved side values for a live preview; the server still
    owns the math. In activated cap-spec mode this delegates to the canonical
    engine preview and never posts ledger entries.
    """
    if cap_spec_mode():
        return _spec_office_breakdown_summary(transaction_file, sides=sides, agent=agent)
    if sides is None:
        sides = billing_sides_summary(transaction_file)

    mapping = agent_sides(transaction_file)
    if agent is None:
        if transaction_file.agent in mapping:
            agent = transaction_file.agent
        elif mapping:
            agent = next(iter(mapping))
        else:
            agent = transaction_file.agent
        represented = set(mapping.get(agent, [])) or represented_sides(transaction_file)
    else:
        represented = set(mapping.get(agent, []))

    commission_cents = 0
    chargeable_commission_cents = 0
    taxable_base_cents = 0
    incomplete_sides = []
    waived_sides = active_split_waivers(transaction_file, agent) if transaction_file.pk else set()
    for side_name in ('buyer', 'seller'):
        if side_name not in represented:
            continue
        values = sides.get(side_name, {}).get('values', {})
        if values.get('state') == 'draft' and values.get('total_cents') is not None:
            commission_cents += values['total_cents']
            if side_name not in waived_sides:
                chargeable_commission_cents += values['total_cents']
                taxable_base_cents += values['commission_cents']
        else:
            incomplete_sides.append(side_name)

    accumulated, posting = legacy_cap_position(transaction_file, agent)
    legacy_inclusive = posting is not None and not posting.excludes_gst
    split_before_gst = None
    annual_cap = agent.annual_cap_cents
    after_cap = agent.fee_after_cap_cents
    represented_waived = bool(represented) and represented.issubset(waived_sides)
    waived_cents = commission_cents - chargeable_commission_cents
    if represented_waived:
        plan_label = 'Fixed plan' if agent.plan == 'fixed' else 'Split plan'
        split_percentage = None if agent.plan == 'fixed' else agent.split_percentage
        split_cents = 0
        projected_cap_cents = accumulated
        cap_status = 'waived'
    elif agent.plan == 'fixed':
        plan_label = 'Fixed plan'
        split_percentage = None
        # Fixed fee is not duplicated per side; waiver of one side only
        # affects the chargeable amount if all represented sides are waived.
        split_cents = agent.fixed_fee_cents
        projected_cap_cents = accumulated
        cap_status = 'fixed'
    else:
        plan_label = 'Split plan'
        split_percentage = agent.split_percentage
        seller = sides.get('seller', {}).get('side')
        if (transaction_file.representation == 'seller' and (transaction_file.deal_type or 'resale') == 'resale'
                and seller and seller.office_split_rate is not None):
            split_percentage = seller.office_split_rate
        split_cents, contribution, cap_status = percentage_office_split(
            agent, accumulated, split_percentage, taxable_base_cents, chargeable_commission_cents,
            historical=legacy_inclusive,
        )
        projected_cap_cents = accumulated + contribution
        if not legacy_inclusive and accumulated < annual_cap:
            split_before_gst = contribution

    if posting:
        projected_cap_cents = accumulated + posting.amount_cents
    final_pay_cents = commission_cents - split_cents
    deduction = monthly_due_deduction_for(transaction_file, agent)
    deduction_cents = deduction.amount_cents if deduction else 0
    net_pay_cents = final_pay_cents - deduction_cents
    if sorted(represented) == ['buyer', 'seller']:
        sides_label = 'both Buyer and Seller sides'
    elif represented:
        sides_label = f'{next(iter(represented)).capitalize()} side'
    else:
        sides_label = 'no represented side'
    return {
        'agent': agent,
        'plan': agent.plan,
        'plan_label': plan_label,
        'split_percentage': split_percentage,
        'fixed_fee_cents': agent.fixed_fee_cents,
        'annual_cap_cents': annual_cap,
        'fee_after_cap_cents': after_cap,
        'represented_sides': sorted(represented),
        'sides_label': sides_label,
        'sides_used': [name for name in ('buyer', 'seller') if name in represented and name not in incomplete_sides],
        'incomplete_sides': incomplete_sides,
        'complete': bool(represented) and not incomplete_sides,
        'commission_cents': commission_cents,
        'office_split_cents': split_cents,
        'split_before_gst_cents': split_before_gst,
        'legacy_inclusive': legacy_inclusive,
        'final_pay_cents': final_pay_cents,
        'commission': from_cents(commission_cents),
        'office_split': from_cents(split_cents),
        'final_pay': from_cents(final_pay_cents),
        'deduction_cents': deduction_cents,
        'deduction': from_cents(deduction_cents),
        'deduction_comment': deduction.comment if deduction else '',
        'net_pay_cents': net_pay_cents,
        'net_pay': from_cents(net_pay_cents),
        'cap_before_cents': accumulated,
        'cap_after_cents': projected_cap_cents,
        'toward_cap_cents': max(0, projected_cap_cents - accumulated),
        'remaining_after_cents': max(0, annual_cap - projected_cap_cents),
        'cap_before': from_cents(accumulated),
        'cap_after': from_cents(projected_cap_cents),
        'cap_progress_percent': (
            min(100, round(projected_cap_cents / annual_cap * 100, 2)) if annual_cap else 0
        ),
        'cap_status': cap_status,
        'cap_posted': cap_posted_for_agent(transaction_file, agent),
        'waived_sides': sorted(waived_sides),
        'waived_cents': waived_cents,
        'waiver_applied': bool(waived_sides),
        'cap_treatment_pending': bool(waived_sides),
        'note': (
            'Split waiver applied: office split set to zero. GST calculation is unchanged; '
            'cap contribution treatment remains pending brokerage confirmation and automatic '
            'cap posting is paused.'
            if waived_sides else
            'Cap figures are recorded when a finalized file has a complete billing draft.'
        ),
    }


def office_breakdowns(transaction_file, sides: dict = None) -> list:
    """One breakdown per represented agent (one entry for same-agent files)."""
    mapping = agent_sides(transaction_file)
    if not mapping:
        return [office_breakdown_summary(transaction_file, sides)]
    return [
        office_breakdown_summary(transaction_file, sides, agent)
        for agent in mapping
    ]


def clear_trust_account_state(transaction_file):
    """Billing state for Clear Your Trust Account on Buyer New Home files.

    Only active, cleared builder commission classification receipts are eligible.
    Regular trust deposits and other trust funds are protected and never included
    in the transfer amount. Hidden when Current Trust is zero.
    """
    from transactions.services import (
        WORKFLOW_BUYER_NEW_HOME, commission_payout_summary, transaction_workflow,
    )
    state = {
        'visible': False,
        'amount_cents': 0,
        'amount': None,
        'destination': 'Coldwell Banker Elite Realty',
        'can_clear': False,
        'reason': '',
        'summary': None,
        'is_new_home': False,
        'eligible_transfer_cents': 0,
    }
    if transaction_workflow(transaction_file) != WORKFLOW_BUYER_NEW_HOME:
        return state
    summary = commission_payout_summary(transaction_file)
    state['summary'] = summary
    state['is_new_home'] = True
    current_cents = max(0, summary.get('current_cents') or 0)
    if current_cents <= 0:
        return state
    state['visible'] = True
    eligible_cents = min(
        max(0, summary.get('eligible_cleared_remaining_cents') or 0),
        current_cents,
        max(0, summary.get('cleared_available_cents') or 0),
    )
    state['amount_cents'] = eligible_cents
    state['amount'] = from_cents(eligible_cents) if eligible_cents > 0 else None
    reason = ''
    can_clear = False
    pending_builder = max(
        0, summary.get('builder_commission_pending_clearance_cents') or 0,
    )
    outstanding_builder = max(
        0, summary.get('outstanding_commission_cents') or 0,
    )
    transferred = max(0, summary.get('transferred_to_chequing_cents') or 0)
    eligible_remaining = max(
        0, summary.get('eligible_commission_remaining_cents') or 0,
    )
    if transaction_file.is_completed:
        reason = 'This file is completed and locked. Reopen completion with a reason first.'
    elif not summary.get('complete'):
        reason = 'Complete and save the Billing commission before clearing trust.'
    elif summary.get('trust_hold_blocked'):
        reason = 'Resolve the trust financial hold or shortfall in Trust first.'
    elif summary.get('stale_reason'):
        reason = summary['stale_reason'] + ' Recalculate the payout figures in Trust first.'
    elif not summary.get('started'):
        if summary.get('status') == 'excess':
            reason = (
                'Builder commission receipts exceed the expected commission by '
                + format_cad_cents(summary.get('excess_cents') or 0)
                + '. Resolve the authorized excess return in Trust first.'
            )
        elif outstanding_builder > 0:
            reason = (
                'Outstanding builder commission of '
                + format_cad_cents(outstanding_builder)
                + '. Record the actual builder commission received before clearing trust.'
            )
        elif (summary.get('outside_required_cents') or 0) > 0:
            reason = 'Pay the outside brokerage share first; use the Trust payout workflow.'
        elif pending_builder > 0:
            reason = (
                format_cad_cents(pending_builder)
                + ' is awaiting bank clearance before transfer.'
            )
        elif eligible_cents <= 0:
            if transferred > 0 and eligible_remaining <= 0:
                reason = (
                    'Builder commission has been transferred to chequing. '
                    'Other trust funds remain protected.'
                )
            else:
                reason = 'No eligible cleared builder commission is available to transfer yet.'
        elif summary.get('can_start'):
            can_clear = True
        else:
            reason = 'Resolve the Trust prerequisites before clearing trust.'
    else:
        if (summary.get('outside_remaining_cents') or 0) > 0:
            reason = 'Record the outside brokerage payment in full in Trust before transferring.'
        elif pending_builder > 0 and eligible_cents <= 0:
            reason = (
                format_cad_cents(pending_builder)
                + ' is awaiting bank clearance before transfer.'
            )
        elif eligible_cents <= 0:
            if transferred > 0 and eligible_remaining <= 0:
                reason = (
                    'Builder commission has been transferred to chequing. '
                    'Other trust funds remain protected.'
                )
            else:
                reason = 'No eligible cleared builder commission is available to transfer yet.'
        elif summary.get('can_transfer'):
            can_clear = True
        else:
            reason = 'Resolve the Trust prerequisites before transferring.'
    state['can_clear'] = can_clear
    state['eligible_transfer_cents'] = eligible_cents if can_clear else 0
    state['reason'] = reason
    return state

def refresh_file_commission(transaction_file, actor=None):
    """Recalculate and persist every represented agent's commission record.

    Called when an admin finalizes a file and again after a billing draft is
    saved. Incomplete represented sides remove a stale row instead of inventing
    an amount. Returns the primary breakdown and its record, while saving one
    ``AgentCommissionRecord`` per represented agent.
    """
    ensure_billing_sides(transaction_file)
    breakdowns = office_breakdowns(transaction_file)
    if not cap_spec_mode():
        for breakdown in breakdowns:
            ensure_cap_period(breakdown['agent'])
    records = {}
    for breakdown in breakdowns:
        records[breakdown['agent'].pk] = sync_commission_record(transaction_file, breakdown)

    represented_ids = [breakdown['agent'].pk for breakdown in breakdowns]
    AgentCommissionRecord.objects.filter(transaction=transaction_file).exclude(
        agent_id__in=represented_ids
    ).delete()

    if actor is not None:
        for breakdown in breakdowns:
            record = records.get(breakdown['agent'].pk)
            if record is not None:
                AuditLog.record(
                    actor, 'Agent commission recorded', 'AgentProfile', breakdown['agent'].pk,
                    f'{transaction_file.file_number} — commission {breakdown["commission"]:,.2f} CAD, '
                    f'office split {breakdown["office_split"]:,.2f} CAD, '
                    f'final pay {breakdown["final_pay"]:,.2f} CAD',
                )

    primary = office_breakdown_summary(transaction_file)
    return primary, records.get(primary['agent'].pk)


def reconcile_agent_commissions(agent: AgentProfile) -> int:
    """Backfill records for finalized files whose billing is already complete.

    Read-only for money: it only upserts ``AgentCommissionRecord`` rows. Used by
    the admin agent page so files finalized before billing was entered still
    appear once their figures exist.
    """
    from transactions.services import files_for_agent

    created = 0
    active_files = files_for_agent(agent).filter(status='active').select_related(
        'agent', 'buyer_agent', 'seller_agent'
    )
    recorded = set(
        AgentCommissionRecord.objects.filter(agent=agent).values_list('transaction_id', flat=True)
    )
    for transaction_file in active_files:
        if transaction_file.pk in recorded:
            continue
        breakdown = office_breakdown_summary(transaction_file, agent=agent)
        if breakdown['complete']:
            sync_commission_record(transaction_file, breakdown)
            created += 1
    return created


def cap_preview(agent: AgentProfile, commission_base: Decimal) -> dict:
    """Illustrative preview. Posting is always disabled until configured."""
    base = round_money(commission_base)
    charge = apply_percentage(base, agent.split_percentage)
    charge_cents = to_cents(charge)
    accumulated = effective_cap_accumulated(agent)
    cap = agent.annual_cap_cents
    projected = accumulated + charge_cents

    if accumulated >= cap:
        status = 'after_cap'
        contribution = 0
        remaining = 0
        fee = from_cents(agent.fee_after_cap_cents)
    elif projected < cap:
        status = 'before_cap'
        contribution = charge
        remaining = from_cents(cap - projected)
        fee = Decimal('0.00')
    elif projected == cap:
        status = 'at_cap'
        contribution = charge
        remaining = Decimal('0.00')
        fee = Decimal('0.00')
    else:
        status = 'crossing'
        contribution = from_cents(max(0, cap - accumulated))
        remaining = Decimal('0.00')
        fee = from_cents(agent.fee_after_cap_cents)

    return {
        'status': status,
        'commission_base': base,
        'percentage': agent.split_percentage,
        'charge': charge,
        'projected_accumulated': from_cents(projected),
        'contribution': contribution,
        'remaining': remaining,
        'fee_after_cap': fee,
        'posting_allowed': False,
        'note': 'Illustrative preview. Crossing and reset rules are not configured; nothing is posted.',
    }


def post_cap_contribution(agent, transaction_file, amount, idempotency_key, period_label=''):
    """Idempotent, overshoot-safe posting. Blocked until policies are configured.

    Uses an atomic conditional UPDATE (SQLite-safe) plus a unique key constraint.
    Repeated calls with the same key cannot create a second contribution.
    In activated cap-spec mode legacy contribution writes are refused so the
    two ledgers can never double-charge a file.
    """
    if cap_spec_mode():
        raise PermissionError(
            'Legacy cap contribution posting is disabled while the commission cap '
            'specification mode is active. Settle the cap through payout Push.'
        )
    config = BusinessConfig.get_singleton()
    if not config.finalisation_available:
        raise PermissionError('Financial posting is unavailable until business policies are configured.')

    ensure_cap_period(agent)
    amount_cents = to_cents(amount)
    if amount_cents <= 0:
        raise ValueError('Contribution must be positive.')

    with transaction.atomic():
        if CapContribution.objects.filter(idempotency_key=idempotency_key).exists():
            return CapContribution.objects.get(idempotency_key=idempotency_key)

        # Compare against the current database value, not a potentially stale
        # in-memory copy, so concurrent writers cannot overshoot the cap.
        updated = AgentProfile.objects.filter(
            pk=agent.pk,
            cap_accumulated_cents__lte=F('annual_cap_cents') - amount_cents,
        ).update(cap_accumulated_cents=F('cap_accumulated_cents') + amount_cents)
        if not updated:
            raise ValueError('Contribution would exceed the annual cap.')

        try:
            # Savepoint keeps the outer transaction usable after a duplicate key.
            with transaction.atomic():
                return CapContribution.objects.create(
                    agent=agent,
                    transaction=transaction_file,
                    amount_cents=amount_cents,
                    period_label=period_label,
                    idempotency_key=idempotency_key,
                )
        except IntegrityError:
            return CapContribution.objects.get(idempotency_key=idempotency_key)


def apply_file_cap_charge(transaction_file, breakdown=None, actor=None) -> dict:
    """Post each represented agent's legacy cap charge once sides are complete.

    In activated cap-spec mode finalization/billing saves are forecasts only:
    no legacy CapContribution/FileCapPosting record is created, and the actual
    charge is settled on payout Push or collapse.
    """
    if cap_spec_mode():
        return {
            'posted': False,
            'contribution': Decimal('0.00'),
            'message': (
                ' Commission cap mode is active: this file updates chronological '
                'cap forecasts now and no cap charge is posted until payout Push.'
            ),
        }
    breakdowns = office_breakdowns(transaction_file)
    if not breakdowns:
        return {
            'posted': False,
            'contribution': Decimal('0.00'),
            'message': ' No represented billing side to add the cap charge.',
        }

    posted_any = False
    total = Decimal('0.00')
    waiting = False
    already = False
    posted_labels = []
    already_labels = []
    waiting_labels = []

    for item in breakdowns:
        agent = item['agent']
        if not item['complete']:
            waiting = True
            waiting_labels.append(agent.full_name)
            continue
        if cap_posted_for_agent(transaction_file, agent):
            already = True
            already_labels.append(agent.full_name)
            continue
        if active_split_waivers(transaction_file, agent):
            waiting = True
            waiting_labels.append(f'{agent.full_name} (split waiver — cap treatment confirmation needed)')
            continue

        contribution = finalization_cap_contribution(transaction_file, item)
        try:
            if contribution > 0:
                post_cap_contribution(
                    agent,
                    transaction_file,
                    contribution,
                    idempotency_key=f'file-cap-{transaction_file.pk}-{agent.pk}',
                    period_label=f'File {transaction_file.file_number}',
                )
                total += contribution
                posted_labels.append(f'{agent.full_name} {contribution:,.2f} CAD')
            else:
                posted_labels.append(f'{agent.full_name} (fixed plan, no cap charge)')
            FileCapPosting.objects.get_or_create(
                file=transaction_file, agent=agent,
                defaults={
                    'amount_cents': to_cents(contribution),
                    'cap_before_cents': item['cap_before_cents'],
                    'excludes_gst': True,
                },
            )
            AuditLog.record(
                actor, 'Cap contribution posted', 'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number} cap posting {contribution:,.2f} CAD '
                f'for {agent.full_name}; no payment executed.',
            )
            posted_any = True
        except (PermissionError, ValueError) as exc:
            return {
                'posted': False,
                'contribution': Decimal('0.00'),
                'message': f' Cap charge for {agent.full_name} was not recorded: {exc}',
            }

    # File-level flag means every represented agent is posted.
    all_posted = cap_posted(transaction_file)
    if transaction_file.cap_posting_done != all_posted:
        transaction_file.cap_posting_done = all_posted
        transaction_file.save(update_fields=['cap_posting_done', 'updated_at'])

    if posted_any:
        message = ' Cap charge added: ' + '; '.join(posted_labels) + '.'
        if waiting_labels:
            message += ' Waiting for: ' + ', '.join(waiting_labels) + '.'
    elif already and not waiting:
        message = ' Already recorded against the cap: ' + ', '.join(already_labels) + '.'
    elif waiting:
        message = ' Complete the represented billing side(s) to add the cap charge.'
        if waiting_labels:
            message += ' Waiting for: ' + ', '.join(waiting_labels) + '.'
    else:
        message = ''
    return {'posted': posted_any or (already and not waiting), 'contribution': total, 'message': message}
