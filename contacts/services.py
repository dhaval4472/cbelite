"""File-contact services shared by the file create/edit views."""
from contacts.models import Contact, FileContact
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
        ).order_by('pk').first()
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
