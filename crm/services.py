"""CRM read helpers, privacy-safe aggregate reporting, recurring reminders.

All contact/lead/activity queries are scoped by agent. Financial values are
never calculated here; reminders only read existing record dates.
"""
from calendar import monthrange
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from agents.models import AgentProfile
from core.models import AuditLog
from crm.models import (
    ContactRecurrenceAction, ContactRecurrenceRule, CrmActivity, CrmContact, Lead,
    PIPELINE_STATUS_CHOICES,
)


def active_contacts(agent=None):
    """Non-voided, non-archived private CRM contacts (optionally for one agent)."""
    qs = CrmContact.objects.filter(
        archived_at__isnull=True, voided_at__isnull=True,
    )
    if agent is not None:
        qs = qs.filter(agent=agent)
    return qs


def contact_dashboard_counts(agent):
    """All normal CRM summary counts in one aggregate query."""
    classifications = [value for value, _ in CrmContact._meta.get_field('classification').choices]
    pipelines = [value for value, _ in PIPELINE_STATUS_CHOICES]
    levels = ['A', 'B', 'C', 'D']
    aggregates = {'total': Count('pk')}
    for value in classifications:
        aggregates[f'stage_{value}'] = Count('pk', filter=Q(classification=value))
    for value in pipelines:
        aggregates[f'pipeline_{value}'] = Count('pk', filter=Q(pipeline_status=value))
    for value in levels:
        aggregates[f'level_{value}'] = Count('pk', filter=Q(database_level=value))
    row = active_contacts(agent).aggregate(**aggregates)
    return {
        'total': row['total'] or 0,
        'classification': {value: row[f'stage_{value}'] or 0 for value in classifications},
        'pipeline': {value: row[f'pipeline_{value}'] or 0 for value in pipelines},
        'levels': {value: row[f'level_{value}'] or 0 for value in levels},
    }


def lead_queryset(agent):
    return Lead.objects.filter(agent=agent)


def activity_queryset(agent):
    return CrmActivity.objects.filter(agent=agent)


def contact_timeline_activities(contact):
    """Activities for a Contact timeline, including explicitly linked legacy leads.

    Includes direct Contact activities and activities on legacy Lead records
    already linked to this Contact for the same agent. No name/email matching
    is inferred, and an activity linked to both is returned only once.
    """
    return activity_queryset(contact.agent).filter(
        Q(crm_contact=contact)
        | Q(
            crm_contact__isnull=True,
            lead__agent=contact.agent,
            lead__crm_contact=contact,
        )
    ).select_related(
        'lead', 'lead__crm_contact', 'crm_contact', 'file', 'completed_by',
    ).order_by('completed_on', 'due_date', '-created_at', '-pk')


def next_follow_up_map(contacts):
    """Return each active contact's earliest outstanding follow-up date.

    Rule: the displayed date is the earliest of:
    - the contact's manually entered ``next_follow_up_date`` (never overwritten),
    - open, dated CRM activities directly linked to the contact or explicitly
      linked through a same-agent legacy Lead, and
    - an active recurring Lead reminder's ``next_due_date``.

    Completed, undated, voided/archived-contact, cross-agent and read-only
    history items are excluded. This helper uses fixed bulk queries rather than
    per-contact lookups so contact lists stay efficient.
    """
    contacts = list(contacts)
    result = {contact.pk: None for contact in contacts}
    active = [
        contact for contact in contacts
        if contact.voided_at is None and contact.archived_at is None
    ]
    if not active:
        return result
    for contact in active:
        if contact.next_follow_up_date and (
            not contact.last_contacted_at or contact.next_follow_up_date >= contact.last_contacted_at
        ):
            result[contact.pk] = contact.next_follow_up_date
    by_id = {contact.pk: contact for contact in active}
    contact_ids = list(by_id)
    agent_ids = {contact.agent_id for contact in active}
    activity_rows = (
        CrmActivity.objects.filter(
            agent_id__in=agent_ids,
            completed_on__isnull=True,
            due_date__isnull=False,
        )
        .filter(
            Q(crm_contact_id__in=contact_ids)
            | Q(crm_contact__isnull=True, lead__crm_contact_id__in=contact_ids)
        )
        .values(
            'agent_id', 'due_date', 'crm_contact_id',
            'lead__crm_contact_id', 'lead__agent_id',
        )
    )
    for row in activity_rows:
        contact = None
        if row['crm_contact_id'] is not None:
            candidate = by_id.get(row['crm_contact_id'])
            if candidate is not None and candidate.agent_id == row['agent_id']:
                contact = candidate
        else:
            candidate = by_id.get(row['lead__crm_contact_id'])
            if (
                candidate is not None
                and candidate.agent_id == row['agent_id']
                and row['lead__agent_id'] == row['agent_id']
            ):
                contact = candidate
        if contact is None:
            continue
        existing = result[contact.pk]
        if existing is None or row['due_date'] < existing:
            result[contact.pk] = row['due_date']

    lead_ids = [
        contact.pk for contact in active if contact.classification == 'lead'
    ]
    if lead_ids:
        rule_rows = ContactRecurrenceRule.objects.filter(
            contact_id__in=lead_ids, active=True,
        ).values('contact_id', 'agent_id', 'next_due_date')
        for row in rule_rows:
            contact = by_id.get(row['contact_id'])
            if (
                contact is None
                or contact.agent_id != row['agent_id']
                or contact.classification != 'lead'
            ):
                continue
            existing = result[contact.pk]
            if existing is None or row['next_due_date'] < existing:
                result[contact.pk] = row['next_due_date']
    return result


def contact_next_follow_up(contact):
    """Return the single derived Next follow-up date for one contact."""
    return next_follow_up_map([contact]).get(contact.pk)


def attach_next_follow_ups(contacts):
    """Attach ``next_follow_up_display`` to contact objects for templates."""
    contacts = list(contacts)
    dates = next_follow_up_map(contacts)
    for contact in contacts:
        contact.next_follow_up_display = dates.get(contact.pk)
    return contacts


def actionable_activities(agent):
    """Open CRM activities that can still be changed by the agent.

    Activities linked to a voided or archived CRM Contact (directly or through
    an explicitly linked legacy Lead) are read-only history and must not appear
    as overdue/upcoming actions that cannot be completed.
    """
    return activity_queryset(agent).filter(
        Q(crm_contact__isnull=True)
        | Q(crm_contact__voided_at__isnull=True, crm_contact__archived_at__isnull=True)
    ).filter(
        Q(lead__crm_contact__isnull=True)
        | Q(
            lead__crm_contact__voided_at__isnull=True,
            lead__crm_contact__archived_at__isnull=True,
        )
    )


def pipeline_counts(agent):
    counts = {value: 0 for value, _ in Lead.STATUS_CHOICES}
    rows = lead_queryset(agent).values('status').annotate(total=Count('pk'))
    for row in rows:
        counts[row['status']] = row['total']
    return counts


def pipeline_value(agent):
    return lead_queryset(agent).filter(
        status__in=['active', 'pending'],
    ).aggregate(total=Sum('value_cents'))['total'] or 0


def overdue_activities(agent, today=None):
    today = today or timezone.localdate()
    return actionable_activities(agent).filter(
        completed_on__isnull=True, due_date__lt=today,
    ).select_related(
        'lead', 'lead__crm_contact', 'contact', 'crm_contact', 'file',
    ).order_by('due_date', 'pk')


def upcoming_activities(agent, days=7, today=None):
    today = today or timezone.localdate()
    end = today + timedelta(days=days)
    return actionable_activities(agent).filter(
        completed_on__isnull=True, due_date__gte=today, due_date__lte=end,
    ).select_related(
        'lead', 'lead__crm_contact', 'contact', 'crm_contact', 'file',
    ).order_by('due_date', 'pk')


def contact_pipeline_counts(agent):
    counts = {value: 0 for value, _ in PIPELINE_STATUS_CHOICES}
    rows = active_contacts(agent).values(
        'pipeline_status',
    ).annotate(total=Count('pk'))
    for row in rows:
        if row['pipeline_status'] in counts:
            counts[row['pipeline_status']] = row['total']
    return counts


def active_contact_count(agent):
    """Active count is CRM contacts with pipeline_status Active.

    Legacy Lead rows are intentionally not added to this number, so a person
    represented by both a CRM contact and a legacy linked lead is never
    double-counted. The legacy lead pipeline remains a separate count.
    """
    return active_contacts(agent).filter(pipeline_status='active').count()


def contact_lifecycle_counts(agent):
    counts = {value: 0 for value, _ in CrmContact._meta.get_field('classification').choices}
    rows = active_contacts(agent).values(
        'classification',
    ).annotate(total=Count('pk'))
    for row in rows:
        counts[row['classification']] = row['total']
    return counts


def contact_level_counts(agent):
    counts = {level: 0 for level in ('A', 'B', 'C', 'D')}
    rows = active_contacts(agent).exclude(
        database_level='',
    ).values('database_level').annotate(total=Count('pk'))
    for row in rows:
        if row['database_level'] in counts:
            counts[row['database_level']] = row['total']
    return counts


def find_crm_duplicates(agent, *, name='', email='', phone='', exclude_pk=None):
    """Possible duplicates in one agent's private CRM (never another agent's)."""
    from django.db.models import Q

    query = Q()
    email = (email or '').strip().lower()
    phone = (phone or '').strip()
    name = (name or '').strip()
    if email:
        query |= Q(email__iexact=email)
    if phone:
        query |= Q(phone__iexact=phone)
    if name:
        query |= Q(name__iexact=name)
    if not query:
        return []
    qs = active_contacts(agent).filter(query)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return list(qs.order_by('name', 'pk')[:10])


def admin_lead_summary(start, end):
    """Aggregate lead counts by agent/status for one date range.

    Only counts and agent names are selected. Lead names, contacts, notes,
    activities and values never enter this result. Legacy lead creation date is
    still the period basis; existing Active/Pending rows are flagged separately.
    """
    rows = Lead.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end,
    ).values('agent_id', 'status').annotate(total=Count('pk')).order_by(
        'agent_id', 'status',
    )
    flagged = Lead.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end,
        lifecycle_mapping_flagged=True,
    ).values('agent_id').annotate(total=Count('pk'))
    flagged_map = {row['agent_id']: row['total'] for row in flagged}
    agents = AgentProfile.objects.filter(
        pk__in={row['agent_id'] for row in rows},
    ).select_related('user')
    agent_names = {agent.pk: agent.full_name for agent in agents}
    by_agent = {}
    for row in rows:
        bucket = by_agent.setdefault(row['agent_id'], {
            'agent_id': row['agent_id'],
            'agent_name': agent_names.get(row['agent_id'], 'Unknown agent'),
            'statuses': {value: 0 for value, _ in Lead.STATUS_CHOICES},
            'total': 0,
            'flagged_count': flagged_map.get(row['agent_id'], 0),
        })
        bucket['statuses'][row['status']] = row['total']
        bucket['total'] += row['total']
    totals = {value: 0 for value, _ in Lead.STATUS_CHOICES}
    for bucket in by_agent.values():
        for value in totals:
            totals[value] += bucket['statuses'][value]
    return {
        'rows': sorted(by_agent.values(), key=lambda row: row['agent_name'].lower()),
        'totals': totals,
        'grand_total': sum(totals.values()),
        'statuses': Lead.STATUS_CHOICES,
        'flagged_total': sum(flagged_map.values()),
    }


def admin_contact_lifecycle_summary(start, end):
    """Aggregate contact lifecycle counts by agent and status (no details).

    This complements the legacy lead report without exposing names, notes,
    roles, levels, activities or referrals.
    """
    rows = CrmContact.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end,
    ).values('agent_id', 'classification').annotate(total=Count('pk'))
    agents = AgentProfile.objects.filter(
        pk__in={row['agent_id'] for row in rows},
    ).select_related('user')
    agent_names = {agent.pk: agent.full_name for agent in agents}
    choices = CrmContact._meta.get_field('classification').choices
    by_agent = {}
    for row in rows:
        bucket = by_agent.setdefault(row['agent_id'], {
            'agent_id': row['agent_id'],
            'agent_name': agent_names.get(row['agent_id'], 'Unknown agent'),
            'statuses': {value: 0 for value, _ in choices},
            'total': 0,
        })
        bucket['statuses'][row['classification']] = row['total']
        bucket['total'] += row['total']
    totals = {value: 0 for value, _ in choices}
    for bucket in by_agent.values():
        for value in totals:
            totals[value] += bucket['statuses'][value]
    return {
        'rows': sorted(by_agent.values(), key=lambda row: row['agent_name'].lower()),
        'totals': totals,
        'grand_total': sum(totals.values()),
        'statuses': choices,
    }


# -- recurring lead reminders ---------------------------------------------

def advance_recurrence_date(due_date, value, unit):
    """Advance a rhythm date; month-end dates clamp to the target month end."""
    value = int(value)
    if value < 1:
        raise ValueError('Recurrence interval must be at least 1.')
    if unit == 'days':
        return due_date + timedelta(days=value)
    if unit == 'weeks':
        return due_date + timedelta(days=7 * value)
    if unit == 'months':
        month_index = due_date.year * 12 + (due_date.month - 1) + value
        year, month = divmod(month_index, 12)
        month += 1
        day = min(due_date.day, monthrange(year, month)[1])
        return date(year, month, day)
    raise ValueError('Unknown recurrence unit.')


def resolve_contact_status(previous_stage, previous_pipeline, chosen_stage,
                           chosen_pipeline):
    """Return synchronized (stage, pipeline) for a submitted status change.

    Forms usually post both selects with one changed. Rules (an explicit
    assumption for Jay): only changed dimensions trigger synchronization;
    Closed/Cancelled on either dimension closes/cancels both; reopening a
    Closed/Cancelled contact through the other dimension sets it to
    Customer/Active (or Database/Lead/Customer + Active when the stage is
    changed). Database/Lead/Customer and Active/Pending otherwise remain
    independent, and no contact is created or deleted.
    """
    chosen_stage = chosen_stage or previous_stage
    chosen_pipeline = chosen_pipeline or previous_pipeline
    stage_changed = chosen_stage != previous_stage
    pipeline_changed = chosen_pipeline != previous_pipeline
    stage, pipeline = previous_stage, previous_pipeline
    if not stage_changed and not pipeline_changed:
        return stage, pipeline
    if stage_changed and pipeline_changed:
        if 'cancelled' in {chosen_stage, chosen_pipeline}:
            return 'cancelled', 'cancelled'
        if 'closed' in {chosen_stage, chosen_pipeline}:
            return 'closed', 'closed'
        return chosen_stage, chosen_pipeline
    if stage_changed:
        stage = chosen_stage
        if stage == 'closed':
            pipeline = 'closed'
        elif stage == 'cancelled':
            pipeline = 'cancelled'
        elif previous_pipeline in {'closed', 'cancelled'}:
            pipeline = 'active'
        return stage, pipeline
    # Only the pipeline status changed.
    pipeline = chosen_pipeline
    if pipeline == 'closed':
        stage = 'closed'
    elif pipeline == 'cancelled':
        stage = 'cancelled'
    elif previous_stage in {'closed', 'cancelled'}:
        stage = 'customer'
    return stage, pipeline


def set_contact_status(contact, new_status=None, actor=None, *, reason='',
                       pipeline_status=None):
    """Change the single agent CRM Status without touching files/leads.

    The stored ``classification`` value is the one user-facing CRM Status.
    ``pipeline_status`` remains accepted for internal/legacy compatibility and
    keeps Closed/Cancelled synchronized, while historical Active/Pending values
    are preserved without an invented mapping. Audit entries contain status
    labels only, never contact names, notes or other private content.
    """
    stage_values = {value for value, _ in CrmContact._meta.get_field('classification').choices}
    pipeline_values = {value for value, _ in PIPELINE_STATUS_CHOICES}
    if new_status is None and pipeline_status is None:
        raise ValueError('Choose a relationship stage or pipeline status.')
    if new_status is not None and new_status not in stage_values:
        raise ValueError('Invalid relationship status.')
    if pipeline_status is not None and pipeline_status not in pipeline_values:
        raise ValueError('Invalid pipeline status.')
    previous_stage = contact.classification
    previous_pipeline = contact.pipeline_status
    target_stage, target_pipeline = resolve_contact_status(
        previous_stage, previous_pipeline, new_status, pipeline_status,
    )
    if target_stage == previous_stage and target_pipeline == previous_pipeline:
        return False, previous_stage, previous_pipeline
    with transaction.atomic():
        contact.classification = target_stage
        contact.pipeline_status = target_pipeline
        contact.save(update_fields=['classification', 'pipeline_status', 'updated_at'])
        if previous_stage == 'lead' and target_stage != 'lead':
            ContactRecurrenceRule.objects.filter(
                contact=contact, active=True,
            ).update(active=False, updated_at=timezone.now())
        # Keep legacy Active/Pending context visible in the audit entry only
        # when the internal compatibility field actually changes.
        summary = f'CRM Status changed from {previous_stage} to {target_stage}'
        if previous_pipeline != target_pipeline:
            summary += (
                f' (internal pipeline {previous_pipeline} to {target_pipeline})'
            )
        if reason:
            summary += f' ({reason})'
        summary += '; private contact content is not recorded.'
        AuditLog.record(
            actor, 'CRM contact status changed', 'CRMContact', contact.pk, summary,
        )
    return True, previous_stage, previous_pipeline


_UNSET = object()


def normalize_contact_label(value):
    """Return a valid stored A–D label, including blank for no label."""
    value = (value or '').strip().upper()
    if value not in {'', 'A', 'B', 'C', 'D'}:
        raise ValueError('Choose a valid A–D label.')
    return value


def update_contact_quick_fields(contact, actor=None, *, classification=None,
                                pipeline_status=None, database_level=_UNSET,
                                reason=''):
    """Apply quick stage/pipeline/label edits consistently.

    Status changes use the same shared transition service as full forms.
    A–D label changes are independent and never touch stage, pipeline,
    reminders, activities, files or any other CRM data.
    """
    update_label = database_level is not _UNSET
    new_label = normalize_contact_label(database_level) if update_label else None
    previous_stage = contact.classification
    previous_pipeline = contact.pipeline_status
    previous_label = contact.database_level
    status_changed = False
    label_changed = False
    with transaction.atomic():
        if classification is not None or pipeline_status is not None:
            status_changed, _, _ = set_contact_status(
                contact, classification, actor,
                pipeline_status=pipeline_status, reason=reason,
            )
        if update_label and new_label != contact.database_level:
            contact.database_level = new_label
            contact.save(update_fields=['database_level', 'updated_at'])
            label_changed = True
            AuditLog.record(
                actor, 'CRM contact label changed', 'CRMContact', contact.pk,
                'A–D label changed; stage, reminders, activities, files and '
                'other contact details were not changed.',
            )
    return {
        'changed': status_changed or label_changed,
        'status_changed': status_changed,
        'label_changed': label_changed,
        'previous_stage': previous_stage,
        'previous_pipeline': previous_pipeline,
        'previous_label': previous_label,
    }


def normalize_void_resulting_stage(value):
    """Return the stored stage for a Contact/Lead void choice, or None."""
    value = (value or '').strip().lower()
    if value in {'contact', 'database'}:
        return 'database'
    if value == 'lead':
        return 'lead'
    return None


def contact_linked_file_ids(contact):
    """Files linked through primary, additional or legacy Lead links."""
    linked = set(contact.primary_files.values_list('pk', flat=True))
    linked.update(contact.file_links.values_list('file_id', flat=True))
    linked.update(
        contact.leads.exclude(file__isnull=True).values_list('file_id', flat=True)
    )
    return linked


def _require_owning_agent(contact, actor):
    if actor is None or getattr(actor, 'role', None) != 'agent':
        raise PermissionError('Only the owning agent can change this private CRM record.')
    profile = getattr(actor, 'agent_profile', None)
    if profile is None or profile.pk != contact.agent_id:
        raise PermissionError('Only the owning agent can change this private CRM record.')


def void_crm_contact(contact, actor, *, resulting_stage='', reason=''):
    """Void a Contact, Lead or Customer without deleting history or changing files.

    - Contact (stored as database): marked voided separately from Closed/Cancelled;
      A-D label, notes, activities, referrals and linked files stay unchanged;
      the record can later be soft-deleted by the owning agent.
    - Lead / Customer: the agent must choose the ongoing person record stage
      Contact (database) or Lead. The record continues with that stage; the
      void action is audited and all other data/labels/links stay unchanged.
    """
    _require_owning_agent(contact, actor)
    if contact.archived_at is not None:
        raise ValueError('This contact has already been deleted.')
    if contact.voided_at is not None:
        raise ValueError('This contact is already voided.')
    stage = contact.classification
    reason = (reason or '').strip()
    if stage == 'database':
        now = timezone.now()
        with transaction.atomic():
            contact.voided_at = now
            contact.voided_by = actor
            contact.void_reason = reason
            contact.save(update_fields=[
                'voided_at', 'voided_by', 'void_reason', 'updated_at',
            ])
            summary = (
                'Contact voided (stored stage database); A–D label, notes, '
                'activities, referrals and linked files preserved. '
                'Private contact content and reason are not recorded.'
            )
            AuditLog.record(
                actor, 'CRM contact voided', 'CRMContact', contact.pk, summary,
            )
        return {
            'voided_contact': True,
            'resulting_stage': 'database',
            'resulting_stage_label': 'Contact (voided)',
        }
    if stage not in {'lead', 'customer'}:
        raise ValueError(
            'Only Contact, Lead or Customer records can be voided. '
            'Closed and Cancelled records keep their existing status controls.'
        )
    target = normalize_void_resulting_stage(resulting_stage)
    if target not in {'database', 'lead'}:
        raise ValueError(
            'Choose whether the ongoing person record should be a Contact or a Lead.'
        )
    previous_pipeline = contact.pipeline_status
    new_pipeline = (
        previous_pipeline if previous_pipeline in {'active', 'pending'} else 'active'
    )
    with transaction.atomic():
        contact.classification = target
        contact.pipeline_status = new_pipeline
        contact.save(update_fields=['classification', 'pipeline_status', 'updated_at'])
        if stage == 'lead' and target != 'lead':
            ContactRecurrenceRule.objects.filter(
                contact=contact, active=True,
            ).update(active=False, updated_at=timezone.now())
        target_label = 'Contact' if target == 'database' else 'Lead'
        summary = (
            f'Voided {stage} stage; ongoing person record set to {target_label}. '
            'A–D label, notes, activities, referrals and linked files preserved. '
            'Private contact content and reason are not recorded.'
        )
        AuditLog.record(
            actor, 'CRM contact voided', 'CRMContact', contact.pk, summary,
        )
    return {
        'voided_contact': False,
        'resulting_stage': target,
        'resulting_stage_label': target_label,
    }


def delete_voided_crm_contact(contact, actor):
    """Soft-delete (archive) a voided Contact; never hard-delete history.

    Linked files are presently blocked with an explicit warning because the
    owner has not confirmed whether linked files should block deletion or only
    require a warning.
    """
    _require_owning_agent(contact, actor)
    if contact.archived_at is not None:
        raise ValueError('This contact has already been deleted.')
    if contact.classification != 'database' or contact.voided_at is None:
        raise ValueError('Only a voided Contact can be deleted. Void the Contact first.')
    linked_ids = contact_linked_file_ids(contact)
    if linked_ids:
        raise ValueError(
            f'This contact is linked to {len(linked_ids)} transaction file(s). '
            'Deletion is unavailable while linked files exist. '
            'No linked file or contact data was changed.'
        )
    with transaction.atomic():
        contact.archived_at = timezone.now()
        contact.archived_by = actor
        contact.save(update_fields=['archived_at', 'archived_by', 'updated_at'])
        AuditLog.record(
            actor, 'CRM contact deleted', 'CRMContact', contact.pk,
            'Voided Contact soft-deleted (archived); history, notes, activities '
            'and referrals preserved. No linked file changed. Private content is not recorded.',
        )
    return contact

def process_recurrence_action(rule, action, actor, *, due_date=None, note=''):
    """Idempotently complete/pass/opt-out one recurring reminder occurrence.

    One unique action row per (rule, due_date) plus a conditional rule update
    makes retries and concurrent double-submits safe on SQLite. Completing logs
    a completed activity; passing never creates a false customer interaction;
    opting out stops the rule and changes Lead -> Database.
    """
    if action not in {'completed', 'passed', 'opt_out'}:
        raise ValueError('Choose a valid reminder action.')
    expected = rule.next_due_date
    if due_date is not None and due_date != expected:
        existing = ContactRecurrenceAction.objects.filter(
            rule=rule, due_date=due_date,
        ).first()
        if existing is not None:
            return {
                'already_processed': True, 'action_record': existing,
                'activity': existing.activity, 'rule': rule,
            }
        raise ValueError('This reminder occurrence has already changed. Refresh and try again.')
    if not rule.active:
        existing = ContactRecurrenceAction.objects.filter(
            rule=rule, due_date=expected,
        ).first()
        if existing is not None:
            return {
                'already_processed': True, 'action_record': existing,
                'activity': existing.activity, 'rule': rule,
            }
        raise ValueError('This recurring reminder is no longer active.')

    existing = ContactRecurrenceAction.objects.filter(
        rule=rule, due_date=expected,
    ).first()
    if existing is not None:
        return {
            'already_processed': True, 'action_record': existing,
            'activity': existing.activity, 'rule': rule,
        }

    acted_on = timezone.localdate()
    key = f'recurrence:{rule.pk}:{expected.isoformat()}'
    try:
        with transaction.atomic():
            contact = rule.contact
            activity = None
            if action == 'completed':
                activity = CrmActivity.objects.create(
                    agent=rule.agent,
                    crm_contact=contact,
                    kind='note',
                    subject='Recurring lead follow-up completed',
                    notes=(note or '').strip(),
                    completed_on=acted_on,
                    completed_by=actor,
                    completed_at=timezone.now(),
                    created_by=actor,
                )
                if contact.last_contacted_at is None or contact.last_contacted_at < acted_on:
                    contact.last_contacted_at = acted_on
                    contact.save(update_fields=['last_contacted_at', 'updated_at'])
            action_record = ContactRecurrenceAction.objects.create(
                rule=rule,
                agent=rule.agent,
                contact=contact,
                due_date=expected,
                acted_on=acted_on,
                action=action,
                actor=actor,
                activity=activity,
                note=(note or '').strip()[:300],
                idempotency_key=key,
            )
            if action == 'opt_out':
                updated = ContactRecurrenceRule.objects.filter(
                    pk=rule.pk, active=True, next_due_date=expected,
                ).update(active=False, updated_at=timezone.now())
                if not updated:
                    raise IntegrityError('Rule changed concurrently.')
                rule.active = False
                if contact.classification == 'lead':
                    contact.classification = 'database'
                    contact.save(update_fields=['classification', 'updated_at'])
                AuditLog.record(
                    actor, 'CRM recurring reminder opted out', 'CRMContact', contact.pk,
                    'Recurring Lead reminder stopped; relationship status changed from '
                    'lead to database. Private contact content is not recorded.',
                )
            else:
                next_due = advance_recurrence_date(
                    expected, rule.interval_value, rule.interval_unit,
                )
                updated = ContactRecurrenceRule.objects.filter(
                    pk=rule.pk, active=True, next_due_date=expected,
                ).update(next_due_date=next_due, updated_at=timezone.now())
                if not updated:
                    raise IntegrityError('Rule changed concurrently.')
                rule.next_due_date = next_due
                if action == 'completed':
                    AuditLog.record(
                        actor, 'CRM recurring reminder completed', 'CRMActivity',
                        activity.pk,
                        'Completed lead follow-up logged; next recurrence scheduled. '
                        'Private activity content is not recorded.',
                    )
                else:
                    AuditLog.record(
                        actor, 'CRM recurring reminder passed', 'CRMContact', contact.pk,
                        'Reminder renewed without logging a customer interaction. '
                        'Private contact content is not recorded.',
                    )
            return {
                'already_processed': False, 'action_record': action_record,
                'activity': activity, 'rule': rule,
            }
    except IntegrityError:
        existing = ContactRecurrenceAction.objects.filter(
            rule=rule, due_date=expected,
        ).first()
        if existing is not None:
            return {
                'already_processed': True, 'action_record': existing,
                'activity': existing.activity, 'rule': rule,
            }
        raise


# -- reminder box ---------------------------------------------------------

def _next_occurrence(month, day, today):
    if not month or not day:
        return None
    year = today.year
    candidate = date(year, month, min(day, monthrange(year, month)[1]))
    if candidate < today:
        year += 1
        candidate = date(year, month, min(day, monthrange(year, month)[1]))
    return candidate


def _status_language(contact):
    status = contact.classification
    labels = dict(CrmContact._meta.get_field('classification').choices)
    return status, labels.get(status, status.title())


def _reminder_item(*, kind, kind_label, title, due_date, contact, detail='',
                   url='', source_type='crm_contact', source_id=None, **extra):
    status, status_label = _status_language(contact)
    # Contact and Lead reminders carry distinct labels and CSS classes; colour
    # is never the only differentiator.
    group = status if status in {'database', 'lead'} else 'customer'
    item = {
        'kind': kind,
        'kind_label': kind_label,
        'title': title,
        'detail': detail,
        'due_date': due_date,
        'url': url,
        'contact': contact,
        'contact_status': status,
        'contact_status_label': status_label,
        'reminder_group': group,
        'reminder_group_label': {
            'database': 'Contact reminder',
            'lead': 'Lead reminder',
            'customer': f'{status_label} reminder',
        }.get(group, 'Customer reminder'),
        'reminder_css': f'reminder-{group}',
        'source_type': source_type,
        'source_id': source_id or contact.pk,
        'overdue': due_date < timezone.localdate(),
        'can_calendar': bool(extra.get('calendar_url')),
    }
    item.update(extra)
    return item


def contact_reminder_box(agent, today=None, days=7):
    """Current/overdue and next-N-days contact reminders for the home page.

    Includes individual next follow-ups, recurring Lead reminders, birthdays,
    and manual house/marriage anniversaries. Existing file-derived home
    anniversaries stay in the existing reminder engine; a manual house date is
    skipped here when a linked primary file has the same month/day so the same
    contact/property/date is not duplicated.
    """
    today = today or timezone.localdate()
    horizon = today + timedelta(days=days)
    current, upcoming = [], []
    contacts = list(
        active_contacts(agent).select_related('referred_by')
        .prefetch_related('primary_files')
    )

    def add(item):
        if item['due_date'] <= horizon:
            if item['due_date'] <= today:
                current.append(item)
            else:
                upcoming.append(item)

    for contact in contacts:
        base_url = f'/crm/contacts/{contact.pk}/'
        if contact.next_follow_up_date:
            add(_reminder_item(
                kind='contact_followup',
                kind_label='Contact follow-up',
                title=f'Follow up with {contact.name}',
                due_date=contact.next_follow_up_date,
                contact=contact,
                detail=(
                    f'Next follow-up · {contact.contact_status_label} contact'
                    + (f' · Label {contact.database_level}' if contact.database_level else '')
                ),
                url=base_url,
                source_type='contact_followup',
                source_id=contact.pk,
                calendar_url=(
                    f'/crm/contacts/{contact.pk}/calendar/'
                    f'?date={contact.next_follow_up_date.isoformat()}&kind=contact_followup'
                ),
            ))
        rule = getattr(contact, 'recurrence_rule', None)
        if (
            contact.classification == 'lead' and rule is not None and rule.active
        ):
            add(_reminder_item(
                kind='lead_recurrence',
                kind_label='Recurring lead reminder',
                title=f'Recurring follow-up — {contact.name}',
                due_date=rule.next_due_date,
                contact=contact,
                detail=(
                    f'Every {rule.interval_value} '
                    f'{rule.get_interval_unit_display().lower()} · {rule.get_due_count_label() if hasattr(rule, "get_due_count_label") else "Complete, Pass or Opt out"}'
                ),
                url=base_url,
                source_type='lead_recurrence',
                source_id=rule.pk,
                rule=rule,
                occurrence_date=rule.next_due_date.isoformat(),
                recurrence_action_url=f'/crm/contacts/{contact.pk}/recurrence/action/',
                calendar_url=(
                    f'/crm/contacts/{contact.pk}/calendar/'
                    f'?date={rule.next_due_date.isoformat()}&kind=lead_recurrence'
                ),
            ))
        if contact.birthday:
            occurrence = _next_occurrence(
                contact.birthday.month, contact.birthday.day, today,
            )
            if occurrence and occurrence <= horizon:
                add(_reminder_item(
                    kind='birthday',
                    kind_label='Birthday',
                    title=f'{contact.name} — birthday',
                    due_date=occurrence,
                    contact=contact,
                    detail='Customer birthday reminder',
                    url=base_url,
                    calendar_url=(
                        f'/crm/contacts/{contact.pk}/calendar/'
                        f'?date={occurrence.isoformat()}&kind=birthday'
                    ),
                ))
        if contact.marriage_anniversary:
            occurrence = _next_occurrence(
                contact.marriage_anniversary.month,
                contact.marriage_anniversary.day,
                today,
            )
            if occurrence and occurrence <= horizon:
                add(_reminder_item(
                    kind='marriage_anniversary',
                    kind_label='Marriage anniversary',
                    title=f'{contact.name} — marriage anniversary',
                    due_date=occurrence,
                    contact=contact,
                    detail='Customer anniversary reminder',
                    url=base_url,
                    calendar_url=(
                        f'/crm/contacts/{contact.pk}/calendar/'
                        f'?date={occurrence.isoformat()}&kind=marriage_anniversary'
                    ),
                ))
        if contact.house_anniversary and contact.bought_through_agent is not False:
            # Avoid duplicating an existing file-derived home anniversary for
            # the same contact/property/date.
            duplicates_file = any(
                transaction_file.possession_date
                and (
                    transaction_file.possession_date.month,
                    transaction_file.possession_date.day,
                ) == (
                    contact.house_anniversary.month,
                    contact.house_anniversary.day,
                )
                for transaction_file in contact.primary_files.all()
                if transaction_file.status not in {'void', 'cancelled'}
            )
            if not duplicates_file:
                occurrence = _next_occurrence(
                    contact.house_anniversary.month,
                    contact.house_anniversary.day,
                    today,
                )
                if occurrence and occurrence <= horizon:
                    add(_reminder_item(
                        kind='house_anniversary',
                        kind_label='House anniversary',
                        title=f'{contact.name} — house anniversary',
                        due_date=occurrence,
                        contact=contact,
                        detail='Customer house anniversary reminder',
                        url=base_url,
                        calendar_url=(
                            f'/crm/contacts/{contact.pk}/calendar/'
                            f'?date={occurrence.isoformat()}&kind=house_anniversary'
                        ),
                    ))

    kind_order = {
        'contact_followup': 1, 'lead_recurrence': 2, 'birthday': 3,
        'house_anniversary': 4, 'marriage_anniversary': 5,
    }
    current.sort(key=lambda item: (
        item['due_date'], kind_order.get(item['kind'], 9), item['title'],
    ))
    upcoming.sort(key=lambda item: (
        item['due_date'], kind_order.get(item['kind'], 9), item['title'],
    ))
    return {
        'today': today,
        'horizon': horizon,
        'current': current,
        'upcoming': upcoming,
        'current_count': len(current),
        'upcoming_count': len(upcoming),
        'total_count': len(current) + len(upcoming),
        'database_count': sum(
            1 for item in current + upcoming if item['reminder_group'] == 'database'
        ),
        'lead_count': sum(
            1 for item in current + upcoming if item['reminder_group'] == 'lead'
        ),
    }
