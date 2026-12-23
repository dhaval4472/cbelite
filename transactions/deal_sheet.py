"""Connected buyer deal-sheet helpers: initial commission, parties, acceptance, approval."""
import hashlib
import json

from django.db import transaction
from django.utils import timezone

from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents


def _split_name(name):
    name = ' '.join((name or '').split()).strip()
    if not name:
        return '', ''
    parts = name.split(' ', 1)
    return parts[0], (parts[1] if len(parts) > 1 else '')


def _contact_phone_and_email(contact_text):
    text = (contact_text or '').strip()
    if not text:
        return '', '', ''
    phone = ''
    email = ''
    parts = [part.strip() for part in text.replace(';', ',').split(',') if part.strip()]
    if len(parts) == 1 and ' ' in parts[0] and '@' not in parts[0] and any(ch.isdigit() for ch in parts[0]) and len(parts[0]) > 30:
        # Allow "Name, phone, email" or free-form "phone / email".
        pass
    for part in parts:
        if '@' in part and not email:
            email = part
        elif not phone:
            phone = part
    if not parts and '@' in text:
        email = text
    if not phone and not email and '@' not in text:
        phone = text
    return phone[:40], email[:254], text


def create_contact_from_party(*, file, role, name, address='', contact='', company='', actor=None):
    """Create one reusable Contact + file snapshot from a deal-sheet column."""
    name = ' '.join((name or '').split()).strip()
    if not name:
        return None
    first_name, last_name = _split_name(name)
    phone, email, _raw = _contact_phone_and_email(contact)
    address = (address or '').strip()
    contact_obj = Contact.objects.create(
        first_name=first_name[:100],
        last_name=last_name[:100],
        company=(company or '').strip()[:150],
        address=address[:200],
        phone=phone,
        email=email,
    )
    link = FileContact(
        file=file, contact=contact_obj, role=role, source='manual',
    )
    link.apply_snapshot(contact_obj)
    link.save()
    AuditLog.record(
        actor, 'Contact added to file', 'TransactionFile', file.pk,
        f'{link.get_role_display()} — {link.snapshot_display_name} (deal sheet)',
    )
    return link


def save_deal_sheet_parties(transaction_file, cleaned, actor=None):
    """Persist the deal-sheet people once and reuse them in Contacts."""
    representation = transaction_file.representation
    created = []
    if representation in {'buyer', 'dual'}:
        buyer_link = create_contact_from_party(
            file=transaction_file, role='buyer',
            name=cleaned.get('buyer_name', ''),
            address=cleaned.get('buyer_address', ''),
            contact=cleaned.get('buyer_contact', ''), actor=actor,
        )
        if buyer_link:
            created.append(buyer_link)
        buyer_lawyer = (cleaned.get('buyer_lawyer') or '').strip()
        if buyer_lawyer:
            link = create_contact_from_party(
                file=transaction_file, role='lawyer_buyer',
                name=buyer_lawyer,
                contact=cleaned.get('buyer_lawyer_contact', ''), actor=actor,
            )
            if link:
                created.append(link)
    if representation in {'seller', 'dual'}:
        seller_link = create_contact_from_party(
            file=transaction_file, role='seller',
            name=cleaned.get('seller_name', ''),
            address=cleaned.get('seller_address', ''),
            contact=cleaned.get('seller_contact', ''), actor=actor,
        )
        if seller_link:
            created.append(seller_link)
        seller_lawyer = (cleaned.get('seller_lawyer') or '').strip()
        if seller_lawyer:
            link = create_contact_from_party(
                file=transaction_file, role='lawyer_seller',
                name=seller_lawyer,
                contact=cleaned.get('seller_lawyer_contact', ''), actor=actor,
            )
            if link:
                created.append(link)
    opposite_name = (cleaned.get('opposite_brokerage_name') or '').strip()
    if opposite_name:
        contact = Contact.objects.filter(
            company__iexact=opposite_name,
        ).order_by('pk').first()
        if contact is None:
            contact = Contact.objects.create(
                company=opposite_name, last_name='', first_name='',
            )
        link = FileContact(file=transaction_file, contact=contact,
                           role='opposite_brokerage', source='manual')
        link.apply_snapshot(contact)
        link.save()
        created.append(link)
        AuditLog.record(
            actor, 'Contact added to file', 'TransactionFile', transaction_file.pk,
            f'Opposite Brokerage — {link.snapshot_display_name} (deal sheet)',
        )
    return created


def save_initial_commission(transaction_file, cleaned, actor=None):
    """Carry the deal-sheet commission into the represented BillingSide once.

    Only draft BillingSide values are written; no cap charge, invoice, trust
    entry, commission posting or payout is created.
    """
    from billing.models import BillingSide
    from billing.services import calculate_side_values, ensure_billing_sides, represented_sides

    ensure_billing_sides(transaction_file)
    representation = transaction_file.representation
    updated = []
    for side_name in ('buyer', 'seller'):
        if representation == 'buyer' and side_name != 'buyer':
            continue
        if representation == 'seller' and side_name != 'seller':
            continue
        mode = (cleaned.get(f'{side_name}_commission_mode') or '%').strip()
        value = cleaned.get(f'{side_name}_commission_value')
        if value is None:
            continue
        side, _ = BillingSide.objects.get_or_create(
            file=transaction_file, side=side_name,
        )
        side.commission_mode = mode or '%'
        side.entered_value = value
        values = calculate_side_values(side, transaction_file)
        side.commission_amount_cents = values.get('commission_cents') or None
        side.gst_cents = values.get('gst_cents') or None
        side.total_cents = values.get('total_cents') or None
        side.calculation_state = values.get('state')
        side.incomplete_reason = values.get('reason', '')
        side.updated_by = actor
        side.save()
        updated.append(side_name)
    if updated and actor is not None:
        AuditLog.record(
            actor, 'Initial commission carried to Billing draft',
            'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_label} — represented-side commission '
            f'carried into Billing draft ({", ".join(updated)}). No charge was posted.',
        )
    return updated


def set_acceptance_date(transaction_file, acceptance_date, actor=None, source=''):
    """Record the single actual offer acceptance date and refresh its deadline."""
    from transactions.models import TrustFileProfile
    profile, created = TrustFileProfile.objects.get_or_create(
        file=transaction_file,
        defaults={
            'side': transaction_file.representation,
            'deal_type': transaction_file.deal_type or 'resale',
            'initial_deposit_held_by_builder': (
                (transaction_file.deal_type or 'resale') == 'shay_homes'
                and transaction_file.representation in {'seller', 'dual'}
            ),
        },
    )
    previous = profile.acceptance_date
    if previous == acceptance_date:
        return False
    profile.acceptance_date = acceptance_date
    profile.updated_by = actor
    profile.save()
    if actor is not None:
        AuditLog.record(
            actor, 'Trust listing transfer deadline recorded', 'TrustFileProfile',
            profile.pk,
            f'{transaction_file.file_number}: offer acceptance date '
            f'{previous or "not recorded"} -> {acceptance_date or "not recorded"}; '
            f'listing transfer deadline {profile.listing_transfer_deadline or "not recorded"} '
            f'(holiday revision {profile.listing_transfer_deadline_holiday_revision or "legacy"}).',
        )
    return True


def payout_approval_payload(transaction_file, preview=None):
    """Deterministic snapshot of the exact figures a Broker approves."""
    from transactions.operations import payout_push_preview
    if preview is None:
        preview = payout_push_preview(transaction_file)
    rows = []
    for row in preview.get('rows') or []:
        agent = row.get('agent')
        rows.append({
            'agent_id': getattr(agent, 'pk', None),
            'agent_name': getattr(agent, 'full_name', ''),
            'side': row.get('side') or '',
            'sides_label': row.get('sides_label') or '',
            'gross_before_gst_cents': row.get('gross_before_gst_cents') or 0,
            'gst_cents': row.get('gst_cents') or 0,
            'gross_including_gst_cents': row.get('gross_including_gst_cents') or 0,
            'office_split_cents': row.get('office_split_cents') or 0,
            'other_deductions_cents': row.get('other_deductions_cents') or 0,
            'net_payout_cents': row.get('net_payout_cents') or 0,
        })
    rows.sort(key=lambda item: (item['agent_id'] or 0, item['side'], item['sides_label']))
    payload = {
        'file_id': transaction_file.pk,
        'status': transaction_file.status,
        'representation': transaction_file.representation,
        'rows': rows,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return payload, hashlib.sha256(raw).hexdigest()


def payout_approval_state(transaction_file, preview=None):
    from transactions.models import PayoutBrokerApproval
    payload, fingerprint = payout_approval_payload(transaction_file, preview=preview)
    approval = PayoutBrokerApproval.objects.filter(file=transaction_file).select_related(
        'approved_by',
    ).first()
    approved = bool(
        approval is not None and approval.approved_by_id
        and approval.approved_at and approval.fingerprint == fingerprint
    )
    stale = bool(
        approval is not None and approval.approved_at
        and approval.fingerprint != fingerprint
    )
    return {
        'approval': approval,
        'approved': approved,
        'stale': stale,
        'approved_by': approval.approved_by if approval else None,
        'approved_at': approval.approved_at if approval else None,
        'fingerprint': fingerprint,
        'rows': payload['rows'],
    }


def set_payout_broker_approval(transaction_file, actor, approved):
    """Only an active Broker can set or clear Broker Review Done."""
    from company.permissions import is_broker
    from transactions.models import PayoutBrokerApproval
    if not is_broker(actor):
        raise PermissionError('Only the Broker can set Broker Review Done.')
    if not approved:
        PayoutBrokerApproval.objects.filter(file=transaction_file).update(
            approved_by=None, approved_at=None, fingerprint='', approved_rows=[],
            updated_at=timezone.now(),
        )
        AuditLog.record(
            actor, 'Broker payout review cleared', 'TransactionFile',
            transaction_file.pk,
            f'{transaction_file.file_number}: Broker Review Done cleared.',
        )
        return None
    payload, fingerprint = payout_approval_payload(transaction_file)
    approval, _ = PayoutBrokerApproval.objects.update_or_create(
        file=transaction_file,
        defaults={
            'approved_by': actor,
            'approved_at': timezone.now(),
            'fingerprint': fingerprint,
            'approved_rows': payload['rows'],
        },
    )
    AuditLog.record(
        actor, 'Broker payout review approved', 'TransactionFile',
        transaction_file.pk,
        f'{transaction_file.file_number}: Broker Review Done set for '
        f'{len(payload["rows"])} agent payout row(s).',
    )
    return approval
