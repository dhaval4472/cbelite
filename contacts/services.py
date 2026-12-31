"""File-contact services shared by the file create/edit views."""
from contacts.models import Contact, FileContact
from core.addresses import mailing_fields
from core.models import AuditLog

ASSIGNED_AGENT_SOURCE = 'assigned_agent'
OUR_COMPANY = 'CB Elite'
OUR_CITY = 'Winnipeg'
OUR_PROVINCE = 'Manitoba'
OUR_COUNTRY = 'Canada'


def _contact_for_agent(agent) -> Contact:
    """Reuse the agent's address-book contact by email, or create it."""
    email = (agent.user.email or '').strip()
    contact = None
    if email:
        contact = Contact.objects.filter(email__iexact=email).order_by('pk').first()
    if contact is not None:
        return contact
    return Contact.objects.create(
        first_name=agent.first_name,
        last_name=agent.last_name,
        company=OUR_COMPANY,
        address=agent.address,
        city=OUR_CITY,
        country=OUR_COUNTRY,
        province=OUR_PROVINCE,
        postal_code=agent.postal_code,
        phone=agent.cell_phone,
        email=email,
    )


def _agent_targets(transaction_file) -> list:
    """(agent, role) pairs for the auto-managed contacts on this file.

    Buyer / Seller files get one office-side contact; a Dual file with the
    same agent gets one Dual contact; a Dual file with different agents gets
    an Office Buyer Side contact for the buyer-side agent and an Office Seller
    Side contact for the seller-side agent.
    """
    from transactions.services import side_agents

    if transaction_file.representation == 'dual' and transaction_file.dual_agent_mode != 'different':
        agent = (
            transaction_file.agent
            or transaction_file.buyer_agent
            or transaction_file.seller_agent
        )
        return [(agent, 'dual')] if agent is not None else []

    mapping = side_agents(transaction_file)
    role_map = {'buyer': 'office_buyer', 'seller': 'office_seller'}
    return [
        (agent, role_map[role]) for role, agent in mapping.items()
        if agent is not None and role in role_map
    ]


def _sync_agent_link(transaction_file, agent, role, actor=None):
    """Create, adopt or update the auto-managed link for one agent."""
    contact = _contact_for_agent(agent)
    link = transaction_file.file_contacts.filter(
        source=ASSIGNED_AGENT_SOURCE, auto_agent=agent,
    ).order_by('pk').first()

    if link is None:
        # Adopt a link that already points at this agent's address-book
        # contact instead of showing a duplicate card.
        link = transaction_file.file_contacts.filter(
            contact=contact,
        ).exclude(source='draft_crm').order_by('pk').first()
        if link is not None:
            changed = []
            if link.source != ASSIGNED_AGENT_SOURCE:
                link.source = ASSIGNED_AGENT_SOURCE
                changed.append('source')
            if link.auto_agent_id != agent.pk:
                link.auto_agent = agent
                changed.append('agent')
            if link.role != role:
                link.role = role
                changed.append('role')
            if changed:
                link.save()
                AuditLog.record(
                    actor, 'Assigned agent contact updated', 'TransactionFile',
                    transaction_file.pk,
                    f'{transaction_file.file_number} — {agent.full_name} contact now '
                    f'{link.get_role_display()} (adopted existing contact).',
                )
            return link

        link = FileContact(
            file=transaction_file, contact=contact, role=role,
            source=ASSIGNED_AGENT_SOURCE, auto_agent=agent,
        )
        link.apply_snapshot(contact)
        link.save()
        AuditLog.record(
            actor, 'Assigned agent added to contacts', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} — {agent.full_name} added as '
            f'{link.get_role_display()} contact automatically.',
        )
        return link

    changed = []
    if link.contact_id != contact.pk:
        link.contact = contact
        link.apply_snapshot(contact)
        changed.append('contact')
    if link.role != role:
        link.role = role
        changed.append('role')
    if changed:
        link.save()
        AuditLog.record(
            actor, 'Assigned agent contact updated', 'TransactionFile', transaction_file.pk,
            f'{transaction_file.file_number} — assigned-agent contact now '
            f'{agent.full_name} / {link.get_role_display()}.',
        )
    return link


def sync_agent_contacts(transaction_file, actor=None):
    """Keep one auto-managed contact per represented agent.

    Manual contacts are never touched. Links that are no longer managed (the
    representation, mode or agent changed) are removed, and an existing link to
    the same address-book contact is adopted rather than duplicated.
    """
    targets = _agent_targets(transaction_file)
    if not targets:
        return []

    links = []
    for agent, role in targets:
        links.append(_sync_agent_link(transaction_file, agent, role, actor=actor))

    target_ids = [agent.pk for agent, _ in targets]
    stale = transaction_file.file_contacts.filter(
        source=ASSIGNED_AGENT_SOURCE,
    ).exclude(auto_agent_id__in=target_ids)
    for link in stale:
        AuditLog.record(
            actor, 'Assigned agent contact removed', 'TransactionFile',
            transaction_file.pk,
            f'{transaction_file.file_number} — auto contact for '
            f'{link.snapshot_display_name} no longer applies.',
        )
        link.delete()

    return links


def sync_assigned_agent_contact(transaction_file, actor=None):
    """Backwards-compatible name for the per-agent contact sync."""
    links = sync_agent_contacts(transaction_file, actor=actor)
    return links[0] if links else None


def crm_file_fields(person):
    """Only the contact details an agent may share with a file."""
    name = person.name.strip().rsplit(None, 1)
    return {
        'first_name': name[0][:100] if name else '',
        'last_name': name[1][:100] if len(name) > 1 else '',
        'phone': person.phone, 'email': person.email, 'company': '',
        **mailing_fields(person.address),
    }


def shared_crm_contact(person, fields):
    """Reuse an explicit link. A CRM name alone is never a match."""
    if person.linked_contact_id is None:
        person.linked_contact = Contact.objects.create(**fields)
        person.save(update_fields=['linked_contact', 'updated_at'])
    return person.linked_contact


def sync_draft_contacts(file, actor):
    """Keep auto-attached buyers/sellers in sync, preserving manual links and snapshots."""
    people = []
    if file.primary_crm_contact_id:
        people.append((file.primary_crm_contact, file.primary_crm_contact_role))
    people.extend((link.contact, link.role) for link in
                  file.crm_links.filter(contact__agent__user=actor).select_related('contact'))
    keep = []
    for person, role in people:
        if person.agent_id != file.agent_id or role not in ('buyer', 'seller'):
            continue
        if person.voided_at or person.archived_at:
            if person.linked_contact_id:
                keep.extend(file.file_contacts.filter(contact_id=person.linked_contact_id)
                            .values_list('pk', flat=True))
            continue
        fields = crm_file_fields(person)
        contact = shared_crm_contact(person, fields)
        link = file.file_contacts.filter(contact=contact, role=role).first()
        if not link:
            link = FileContact(file=file, contact=contact, role=role, source='draft_crm')
            link.apply_snapshot(Contact(**fields))
            link.save()
            AuditLog.record(actor, 'Draft party attached', 'TransactionFile', file.pk, role)
        keep.append(link.pk)
    stale = file.file_contacts.filter(source='draft_crm').exclude(pk__in=keep)
    for link in stale:
        AuditLog.record(actor, 'Draft party detached', 'TransactionFile', file.pk, link.role)
        link.delete()


def can_add_file_contacts(user, file):
    """The caller must first restrict the file to the signed-in user's scope."""
    return file.status != 'void' and (
        user.role == 'admin' or (user.role == 'agent' and file.status != 'cancelled' and not file.is_completed)
    )


def office_payer_names(user, query=''):
    """Reuse the recorded name, never the transaction details or an assumed role."""
    from company.permissions import is_office_user
    from transactions.models import TrustBalancePayment, TrustDeposit

    if not is_office_user(user):
        return []
    names = set()
    for model, field in ((TrustDeposit, 'payer'), (TrustBalancePayment, 'received_from')):
        records = model.objects.filter(
            is_void=False, reversal_payout=None, reverses_payout=None, amount_cents__gt=0,
        ).exclude(file__status='void').exclude(**{field: ''})
        if query:
            records = records.filter(**{field + '__icontains': query})
        values = records.order_by(field).values_list(field, flat=True).distinct()
        names.update(' '.join(name.split()) for name in (values[:20] if query else values))
    return sorted(names - {'', 'Client / Depositor'}, key=str.casefold)


def attach_billing_contact(file, side, company, name, actor):
    """Link the chosen professional without overwriting any saved contact."""
    from contacts.models import Contact, FileContact
    if actor.role != 'admin':
        raise PermissionError
    if not company:
        return
    parts = name.strip().rsplit(None, 1)
    first, last = (parts[0] if parts else ''), (parts[1] if len(parts) > 1 else '')
    candidates = Contact.objects.filter(
        file_links__role='opposite_brokerage', company__iexact=company,
        first_name__iexact=first, last_name__iexact=last,
    ).distinct()
    person = candidates.filter(file_links__file=file).first()
    if person is None:
        person = candidates.first() if candidates.count() == 1 else None
    if person is None:
        person = Contact.objects.create(company=company, first_name=first, last_name=last)
    if not FileContact.objects.filter(file=file, role='opposite_brokerage', contact=person).exists():
        link = FileContact(file=file, role='opposite_brokerage', contact=person)
        link.apply_snapshot()
        link.save()
        AuditLog.record(actor, 'Opposite brokerage linked from Billing', 'FileContact', link.pk, file.file_label)
    side.brokerage_contact = person
    side.brokerage_contact_manual = True
