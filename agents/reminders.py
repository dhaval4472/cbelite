"""Birthday, home-purchase anniversary and MSC reminder calculations.

All dates are derived from records the portal already owns. Nothing here sends
money or changes a transaction file; the functions only build read-only event
lists for dashboards and the daily email command.
"""
from calendar import monthrange
from datetime import date, timedelta

from django.db.models import Q
from django.utils import timezone

from agents.models import AgentProfile, ReminderAction
from contacts.models import FileContact
from crm.models import CrmActivity, CrmContact, Lead
from transactions.models import TransactionFile
from transactions.services import files_for_user

EVENT_BIRTHDAY = 'birthday'
EVENT_WORK_ANNIVERSARY = 'work_anniversary'
EVENT_HOME_ANNIVERSARY = 'home_anniversary'
EVENT_HOUSE_ANNIVERSARY = 'house_anniversary'
EVENT_MARRIAGE_ANNIVERSARY = 'marriage_anniversary'
EVENT_MSC = 'msc_renewal'
EVENT_POSSESSION = 'possession'
EVENT_CONDITION = 'condition_removal'
EVENT_ACTIVITY = 'activity'
EVENT_CONTACT_FOLLOWUP = 'contact_followup'
EVENT_LEAD_FOLLOWUP = 'lead_followup'
EVENT_INACTIVITY = 'inactivity'

EVENT_LABELS = {
    EVENT_BIRTHDAY: 'Birthday',
    EVENT_WORK_ANNIVERSARY: 'Work anniversary',
    EVENT_HOME_ANNIVERSARY: 'Home purchase anniversary',
    EVENT_HOUSE_ANNIVERSARY: 'House anniversary',
    EVENT_MARRIAGE_ANNIVERSARY: 'Marriage anniversary',
    EVENT_MSC: 'MSC renewal',
    EVENT_CONDITION: 'Condition removal',
    EVENT_POSSESSION: 'Possession date',
    EVENT_ACTIVITY: 'CRM activity',
    EVENT_CONTACT_FOLLOWUP: 'Contact follow-up',
    EVENT_LEAD_FOLLOWUP: 'Lead follow-up',
    EVENT_INACTIVITY: 'Inactivity follow-up',
}
EVENT_ORDER = {
    EVENT_CONDITION: 0,
    EVENT_ACTIVITY: 1,
    EVENT_CONTACT_FOLLOWUP: 2,
    EVENT_LEAD_FOLLOWUP: 3,
    EVENT_INACTIVITY: 4,
    EVENT_BIRTHDAY: 5,
    EVENT_HOME_ANNIVERSARY: 6,
    EVENT_HOUSE_ANNIVERSARY: 7,
    EVENT_MARRIAGE_ANNIVERSARY: 8,
    EVENT_MSC: 9,
    EVENT_WORK_ANNIVERSARY: 10,
}

CONDITION_DATE_FIELDS = (
    ('condition_removal_date', 'Condition removal', 'condition'),
    ('mortgage_condition_date', 'Mortgage approval condition', 'mortgage_condition'),
    ('inspection_condition_date', 'Home inspection condition', 'inspection_condition'),
    ('lawyer_condition_date', "Lawyer's approval condition", 'lawyer_condition'),
    ('other_condition_date', 'Other condition', 'other_condition'),
)


def add_months(value, months):
    month_index = value.year * 12 + (value.month - 1) + months
    year, month = divmod(month_index, 12)
    month += 1
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def _date_in_year(value, year, month):
    """Return the same month/day in ``year``, clamping 29 February."""
    if value is None:
        return None
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def _next_occurrence(month, day, today):
    if not month or not day:
        return None
    year = today.year
    candidate = date(year, month, min(day, monthrange(year, month)[1]))
    if candidate < today:
        year += 1
        candidate = date(year, month, min(day, monthrange(year, month)[1]))
    return candidate


def _scope_files(user):
    if user.role == 'admin':
        return TransactionFile.objects.filter(review_status='approved').exclude(
            status__in=['void', 'cancelled'],
        )
    return files_for_user(user).filter(review_status='approved').exclude(
        status__in=['void', 'cancelled'],
    )


def _profiles_in_scope(user):
    if user.role == 'admin':
        return AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True,
        )
    profile = getattr(user, 'agent_profile', None)
    return AgentProfile.objects.select_related('user').filter(pk=profile.pk) if profile else AgentProfile.objects.none()


def _event(kind, when, title, detail='', url='', **extra):
    event = {
        'kind': kind,
        'kind_label': EVENT_LABELS.get(kind, kind),
        'date': when,
        'title': title,
        'detail': detail,
        'url': url,
    }
    event.update(extra)
    return event


def _buyer_names(file):
    names = []
    for link in file.file_contacts.all():
        if link.role == 'buyer':
            name = link.snapshot_display_name
            if name and name not in names:
                names.append(name)
    return names


def _home_anniversary_events(files, year, month):
    events = []
    for transaction_file in files:
        possession = transaction_file.possession_date
        if possession is None or possession.month != month:
            continue
        buyers = _buyer_names(transaction_file)
        detail = transaction_file.address
        if buyers:
            detail = f'{detail} · {", ".join(buyers)}'
        events.append(_event(
            EVENT_HOME_ANNIVERSARY,
            _date_in_year(possession, year, month),
            f'Home purchase anniversary — {transaction_file.address}',
            detail,
            f'/files/{transaction_file.pk}/',
            file_pk=transaction_file.pk,
        ))
    return events


def _crm_contact_anniversary_events(agent, year, month):
    events = []
    for contact in CrmContact.objects.filter(agent=agent, voided_at__isnull=True, archived_at__isnull=True):
        for field, kind, label in (
            ('house_anniversary', EVENT_HOUSE_ANNIVERSARY, 'House anniversary'),
            ('marriage_anniversary', EVENT_MARRIAGE_ANNIVERSARY, 'Marriage anniversary'),
        ):
            value = getattr(contact, field)
            if value is None or value.month != month:
                continue
            if field == 'house_anniversary' and contact.bought_through_agent is False:
                continue
            if field == 'house_anniversary':
                duplicate_file = any(
                    transaction_file.possession_date
                    and transaction_file.possession_date.month == value.month
                    and transaction_file.possession_date.day == value.day
                    for transaction_file in contact.primary_files.filter(
                        review_status='approved',
                    ).exclude(status__in=['void', 'cancelled'])
                )
                if duplicate_file:
                    continue
            events.append(_event(
                kind,
                _date_in_year(value, year, month),
                f'{contact.name} — {label.lower()}',
                'Private CRM contact anniversary',
                f'/crm/contacts/{contact.pk}/',
            ))
    return events


def _contact_birthday_events(files, year, month):
    events = []
    seen = set()
    links = FileContact.objects.filter(file__in=files).select_related(
        'contact', 'file',
    ).order_by('file_id', 'pk')
    for link in links:
        contact = link.contact
        dob = contact.dob
        if dob is None or dob.month != month:
            continue
        key = (contact.pk, dob.day)
        if key in seen:
            continue
        seen.add(key)
        events.append(_event(
            EVENT_BIRTHDAY,
            _date_in_year(dob, year, month),
            f'{contact.display_name} — birthday',
            f'Contact on {link.file.file_number} · {link.file.address}',
            f'/files/{link.file_id}/',
        ))
    return events


def _crm_contact_birthday_events(agent, year, month):
    events = []
    for contact in CrmContact.objects.filter(agent=agent, birthday__isnull=False, voided_at__isnull=True, archived_at__isnull=True):
        if contact.birthday.month != month:
            continue
        events.append(_event(
            EVENT_BIRTHDAY,
            _date_in_year(contact.birthday, year, month),
            f'{contact.name} — birthday',
            'Private CRM contact',
            f'/crm/contacts/{contact.pk}/',
        ))
    return events


def _agent_date_events(profiles, year, month):
    events = []
    for profile in profiles:
        if profile.dob and profile.dob.month == month:
            events.append(_event(
                EVENT_BIRTHDAY,
                _date_in_year(profile.dob, year, month),
                f'{profile.full_name} — birthday',
                'Agent birthday',
            ))
        if profile.date_joined_cb and profile.date_joined_cb.month == month:
            events.append(_event(
                EVENT_WORK_ANNIVERSARY,
                _date_in_year(profile.date_joined_cb, year, month),
                f'{profile.full_name} — CB Elite anniversary',
                f'Joined {profile.date_joined_cb:%B %Y}',
            ))
        if profile.msc_renewal_month == month and profile.msc_renewal_day:
            day = min(profile.msc_renewal_day, monthrange(year, month)[1])
            events.append(_event(
                EVENT_MSC,
                date(year, month, day),
                f'{profile.full_name} — MSC renewal',
                'MSC renewal date',
            ))
    return events


def _followup_files(user):
    return files_for_user(user).filter(
        Q(review_status='approved') |
        Q(created_by=user, review_status__in=['draft', 'corrections_requested', 'under_review'])
    ).exclude(status__in=['sold', 'cancelled']).prefetch_related('conditions')


def file_date_events(agent):
    """Assigned file dates, independent of the optional Google connection."""
    events = []
    for file in _followup_files(agent.user):
        dates = [(file.possession_date, EVENT_POSSESSION, 'Possession')]
        if agent.notify_condition_reminders:
            dates.extend((row.effective_deadline, EVENT_CONDITION, row.display_name)
                         for row in file.conditions.all() if not row.actual_removal_date)
        for due, kind, label in dates:
            if due:
                events.append(_event(kind, due, f'{label} — {file.address}',
                                     file.file_label, url=f'/my-files/{file.pk}/'))
    return sorted(events, key=lambda event: (event['date'], event['title']))


def month_events(user, on_date=None):
    """All reminder events this month, scoped to an agent or the brokerage.

    Agents see only their own profile dates and contacts/files assigned to them.
    Administrators see the brokerage-wide summary used on the overview page.
    """
    on_date = on_date or timezone.localdate()
    year, month = on_date.year, on_date.month
    profiles = _profiles_in_scope(user)
    files = list(_scope_files(user).prefetch_related('file_contacts'))
    events = _agent_date_events(profiles, year, month)
    events.extend(_contact_birthday_events(files, year, month))
    events.extend(_home_anniversary_events(files, year, month))
    if user.role == 'agent':
        profile = getattr(user, 'agent_profile', None)
        if profile is not None:
            events.extend(_crm_contact_birthday_events(profile, year, month))
            events.extend(_crm_contact_anniversary_events(profile, year, month))
            events.extend(event for event in file_date_events(profile)
                          if (event['date'].year, event['date'].month) == (year, month))
            allowed = {
                EVENT_BIRTHDAY: profile.notify_birthdays,
                EVENT_WORK_ANNIVERSARY: profile.notify_work_anniversaries,
                EVENT_HOME_ANNIVERSARY: profile.notify_home_anniversaries,
                EVENT_HOUSE_ANNIVERSARY: profile.notify_home_anniversaries,
                EVENT_MARRIAGE_ANNIVERSARY: profile.notify_home_anniversaries,
            }
            # MSC renewal dates are retained by administrators only.
            events = [
                event for event in events
                if event['kind'] != EVENT_MSC and allowed.get(event['kind'], True)
            ]
    events.sort(key=lambda event: (
        event['date'], EVENT_ORDER.get(event['kind'], 99), event['title'],
    ))
    return events


def month_event_counts(events):
    counts = {kind: 0 for kind in EVENT_LABELS}
    for event in events:
        counts[event['kind']] = counts.get(event['kind'], 0) + 1
    # The dashboard "Home anniversaries" card covers both file home-purchase
    # anniversaries and private CRM house anniversaries listed in This month.
    counts[EVENT_HOME_ANNIVERSARY] = (
        counts.get(EVENT_HOME_ANNIVERSARY, 0)
        + counts.get(EVENT_HOUSE_ANNIVERSARY, 0)
    )
    return counts


def _action_item(kind, key, title, due, detail='', url='', source_type='',
                 source_id=None, category='transaction', **extra):
    item = {
        'kind': kind,
        'kind_label': EVENT_LABELS.get(kind, kind),
        'key': key,
        'title': title,
        'detail': detail,
        'due_date': due,
        'url': url,
        'source_type': source_type,
        'source_id': source_id,
        'category': category,
        'overdue': False,
        'postponed': False,
    }
    item.update(extra)
    return item


def _buyer_contact_names(transaction_file):
    names = []
    for link in transaction_file.file_contacts.all():
        if link.role == 'buyer' and link.snapshot_display_name:
            names.append(link.snapshot_display_name)
    contact = transaction_file.primary_crm_contact
    if contact is not None and transaction_file.primary_crm_contact_role == 'buyer':
        names.append(contact.name)
    return list(dict.fromkeys(names))


def _contact_last_touch(contact):
    latest = contact.activities.filter(completed_on__isnull=False).order_by(
        '-completed_on',
    ).values_list('completed_on', flat=True).first()
    values = [value for value in (contact.last_contacted_at, latest) if value]
    if values:
        return max(values)
    return contact.created_at.date()


def agent_action_items(agent, today=None, horizon_days=60):
    """Build Today's Actions items for one agent.

    Preferences control which categories are generated. Done/postponed state is
    layered on with :class:`ReminderAction`; activity/follow-up sources also
    update the underlying CRM record when an action is completed or postponed.
    """
    today = today or timezone.localdate()
    horizon = today + timedelta(days=horizon_days)
    items = {}
    files = list(
        files_for_user(agent.user).filter(review_status='approved')
        .exclude(status__in=['void', 'cancelled'])
        .select_related('primary_crm_contact')
        .prefetch_related('file_contacts__contact')
    )

    if agent.notify_condition_reminders:
        for transaction_file in _followup_files(agent.user):
            if transaction_file.status in {'sold', 'void', 'cancelled'}:
                continue
            for field_name, label, short_name in CONDITION_DATE_FIELDS:
                due = getattr(transaction_file, field_name, None)
                if due is None or due > horizon:
                    continue
                display_label = label
                if field_name == 'other_condition_date':
                    custom = (getattr(transaction_file, 'other_condition_text', '') or '').strip()
                    if custom:
                        display_label = custom
                if field_name == 'condition_removal_date':
                    key = f'condition:{transaction_file.pk}:{due.isoformat()}'
                    title = f'Condition removal — {transaction_file.address}'
                else:
                    key = f'condition:{transaction_file.pk}:{short_name}:{due.isoformat()}'
                    title = f'{display_label} — {transaction_file.address}'
                items[key] = _action_item(
                    EVENT_CONDITION, key, title, due,
                    detail=(
                        f'File {transaction_file.file_number}; confirm the '
                        f'{display_label.lower()} deadline/status.'
                    ),
                    url=f'/my-files/{transaction_file.pk}/',
                    source_type='file_condition',
                    source_id=transaction_file.pk,
                    condition_field=field_name,
                    condition_label=display_label,
                )
            for condition in transaction_file.conditions.all():
                if condition.actual_removal_date:
                    continue
                due = condition.effective_deadline
                if due is None or due > horizon:
                    continue
                key = f'file_condition:{transaction_file.pk}:{condition.pk}:{due.isoformat()}'
                items[key] = _action_item(
                    EVENT_CONDITION, key,
                    f'{condition.display_name} — {transaction_file.address}',
                    due,
                    detail=f'{transaction_file.file_label} · condition deadline.',
                    url=f'/my-files/{transaction_file.pk}/',
                    source_type='file_condition',
                    source_id=transaction_file.pk,
                    condition_field='file_condition',
                    condition_id=condition.pk,
                    condition_label=condition.display_name,
                )

    if agent.notify_lead_followups:
        for activity in CrmActivity.objects.filter(
            agent=agent, completed_on__isnull=True, due_date__isnull=False,
        ).filter(
            # Read-only history on voided/archived Contacts is not an action,
            # including activities on explicitly linked legacy leads.
            Q(crm_contact__isnull=True)
            | Q(crm_contact__voided_at__isnull=True, crm_contact__archived_at__isnull=True)
        ).filter(
            Q(lead__crm_contact__isnull=True)
            | Q(
                lead__crm_contact__voided_at__isnull=True,
                lead__crm_contact__archived_at__isnull=True,
            )
        ).select_related('lead', 'lead__crm_contact', 'crm_contact', 'file'):
            if activity.due_date > horizon:
                continue
            key = f'activity:{activity.pk}:{activity.due_date.isoformat()}'
            items[key] = _action_item(
                EVENT_ACTIVITY, key, activity.subject, activity.due_date,
                detail=(f'{activity.crm_contact.name} · {activity.get_kind_display()}'
                        if activity.crm_contact_id and activity.crm_contact.agent_id == agent.pk
                        else activity.get_kind_display()),
                url=f'/crm/activities/{activity.pk}/edit/',
                source_type='activity',
                source_id=activity.pk,
                category='transaction' if activity.file_id else 'prospect',
            )
            items[key]['file_id'] = activity.file_id
        for contact in CrmContact.objects.filter(
            agent=agent, next_follow_up_date__isnull=False,
            voided_at__isnull=True, archived_at__isnull=True,
        ):
            if contact.next_follow_up_date > horizon:
                continue
            key = f'contact_followup:{contact.pk}:{contact.next_follow_up_date.isoformat()}'
            items[key] = _action_item(
                EVENT_CONTACT_FOLLOWUP, key,
                f'Follow up with {contact.name}', contact.next_follow_up_date,
                detail='Private CRM contact follow-up.',
                url=f'/crm/contacts/{contact.pk}/',
                source_type='crm_contact',
                source_id=contact.pk,
                category='prospect',
            )
        for lead in Lead.objects.filter(
            agent=agent, status__in={'active', 'pending'},
            next_action_date__isnull=False,
        ):
            if lead.next_action_date > horizon:
                continue
            key = f'lead_followup:{lead.pk}:{lead.next_action_date.isoformat()}'
            items[key] = _action_item(
                EVENT_LEAD_FOLLOWUP, key,
                f'{lead.name} — {lead.next_action or "Follow up"}',
                lead.next_action_date,
                detail='Lead next action.',
                url=f'/crm/leads/{lead.pk}/',
                source_type='lead',
                source_id=lead.pk,
                category='prospect',
            )

    if agent.notify_birthdays:
        for contact in CrmContact.objects.filter(agent=agent, birthday__isnull=False, voided_at__isnull=True, archived_at__isnull=True):
            occurrence = _next_occurrence(
                contact.birthday.month, contact.birthday.day, today,
            )
            if occurrence is None or occurrence > horizon:
                continue
            key = f'crm_birthday:{contact.pk}:{occurrence.year}'
            items[key] = _action_item(
                EVENT_BIRTHDAY, key, f'{contact.name} — birthday', occurrence,
                detail='Private CRM contact birthday.',
                url=f'/crm/contacts/{contact.pk}/',
                source_type='crm_contact',
                source_id=contact.pk,
                category='prospect',
            )
        seen_contacts = set()
        for link in FileContact.objects.filter(
            file__in=files, contact__dob__isnull=False,
        ).select_related('contact', 'file'):
            if link.contact_id in seen_contacts:
                continue
            seen_contacts.add(link.contact_id)
            dob = link.contact.dob
            occurrence = _next_occurrence(dob.month, dob.day, today)
            if occurrence is None or occurrence > horizon:
                continue
            key = f'file_birthday:{link.contact_id}:{occurrence.year}'
            items[key] = _action_item(
                EVENT_BIRTHDAY, key,
                f'{link.contact.display_name} — birthday', occurrence,
                detail=f'Contact on {link.file.file_number} · {link.file.address}',
                url=f'/my-files/{link.file_id}/',
                source_type='file_contact',
                source_id=link.contact_id,
            )

    if agent.notify_home_anniversaries or agent.notify_home_six_month \
            or agent.notify_home_one_year:
        for transaction_file in files:
            possession = transaction_file.possession_date
            if possession is None or transaction_file.representation not in {'buyer', 'dual'}:
                continue
            buyers = _buyer_contact_names(transaction_file)
            detail = transaction_file.address
            if buyers:
                detail = f'{detail} · {", ".join(buyers)}'
            if agent.notify_home_six_month:
                six_month = add_months(possession, 6)
                if today - timedelta(days=30) <= six_month <= horizon:
                    key = f'home_six_month:{transaction_file.pk}:{six_month.isoformat()}'
                    items[key] = _action_item(
                        EVENT_HOME_ANNIVERSARY, key,
                        f'Six-month home anniversary — {transaction_file.address}',
                        six_month, detail=detail,
                        url=f'/my-files/{transaction_file.pk}/',
                        source_type='home_anniversary',
                        source_id=transaction_file.pk,
                    )
            if agent.notify_home_one_year:
                one_year = add_months(possession, 12)
                if today - timedelta(days=30) <= one_year <= horizon:
                    key = f'home_one_year:{transaction_file.pk}:{one_year.isoformat()}'
                    items[key] = _action_item(
                        EVENT_HOME_ANNIVERSARY, key,
                        f'One-year home anniversary — {transaction_file.address}',
                        one_year, detail=detail,
                        url=f'/my-files/{transaction_file.pk}/',
                        source_type='home_anniversary',
                        source_id=transaction_file.pk,
                    )
            if agent.notify_home_anniversaries:
                occurrence = _next_occurrence(
                    possession.month, possession.day, today,
                )
                if occurrence is not None and occurrence <= horizon:
                    if (
                        occurrence.year - possession.year == 1
                        and agent.notify_home_one_year
                    ):
                        continue
                    key = f'home_yearly:{transaction_file.pk}:{occurrence.year}'
                    items[key] = _action_item(
                        EVENT_HOME_ANNIVERSARY, key,
                        f'Home purchase anniversary — {transaction_file.address}',
                        occurrence, detail=detail,
                        url=f'/my-files/{transaction_file.pk}/',
                        source_type='home_anniversary',
                        source_id=transaction_file.pk,
                    )

    if agent.notify_home_anniversaries:
        for contact in CrmContact.objects.filter(agent=agent, voided_at__isnull=True, archived_at__isnull=True):
            for field, kind, label in (
                ('house_anniversary', EVENT_HOUSE_ANNIVERSARY, 'House anniversary'),
                ('marriage_anniversary', EVENT_MARRIAGE_ANNIVERSARY, 'Marriage anniversary'),
            ):
                value = getattr(contact, field)
                if value is None:
                    continue
                if field == 'house_anniversary' and contact.bought_through_agent is False:
                    continue
                if field == 'house_anniversary' and any(
                    transaction_file.possession_date
                    and transaction_file.possession_date.month == value.month
                    and transaction_file.possession_date.day == value.day
                    for transaction_file in contact.primary_files.filter(
                        review_status='approved',
                    ).exclude(status__in=['void', 'cancelled'])
                ):
                    continue
                occurrence = _next_occurrence(value.month, value.day, today)
                if occurrence is None or occurrence > horizon:
                    continue
                key = f'crm_{kind}:{contact.pk}:{occurrence.year}'
                items[key] = _action_item(
                    kind, key, f'{contact.name} — {label.lower()}', occurrence,
                    detail='Private CRM contact anniversary.',
                    url=f'/crm/contacts/{contact.pk}/',
                    source_type='crm_contact', source_id=contact.pk,
                    category='prospect',
                )

    if agent.notify_inactivity:
        for contact in CrmContact.objects.filter(agent=agent, voided_at__isnull=True, archived_at__isnull=True):
            last_touch = _contact_last_touch(contact)
            days_since = (today - last_touch).days
            if days_since < agent.inactivity_reminder_days:
                continue
            due = last_touch + timedelta(days=agent.inactivity_reminder_days)
            if due > horizon:
                continue
            key = f'inactivity:{contact.pk}:{last_touch.isoformat()}:{agent.inactivity_reminder_days}'
            items[key] = _action_item(
                EVENT_INACTIVITY, key,
                f'No recent contact — {contact.name}', due,
                detail=f'No logged client communication for {days_since} day(s).',
                url=f'/crm/contacts/{contact.pk}/',
                source_type='crm_contact_inactivity',
                source_id=contact.pk,
                category='prospect',
            )

    overrides = {
        action.item_key: action for action in ReminderAction.objects.filter(
            user=agent.user,
        )
    }
    result = []
    for item in items.values():
        action = overrides.get(item['key'])
        if action is not None and action.status == 'done':
            continue
        if action is not None and action.status == 'postponed' and action.postponed_until:
            item['due_date'] = action.postponed_until
            item['postponed'] = True
        item['overdue'] = item['due_date'] < today
        result.append(item)
    result.sort(key=lambda item: (
        item['due_date'], EVENT_ORDER.get(item['kind'], 99), item['title'],
    ))
    return result


def split_action_items(items, today):
    return {
        'overdue': [item for item in items if item['due_date'] < today],
        'today': [item for item in items if item['due_date'] == today],
        'upcoming': [item for item in items if item['due_date'] > today],
    }


CLIENT_FOLLOWUP_KINDS = {
    EVENT_ACTIVITY, EVENT_CONTACT_FOLLOWUP, EVENT_LEAD_FOLLOWUP, EVENT_INACTIVITY,
}


def home_followup_groups(agent, action_items, today=None, horizon_days=60):
    """Split the home page's due follow-ups into client and file groups.

    Client follow-ups are CRM/contact/lead follow-up activities and reminders.
    File follow-ups are file deadlines, file-linked CRM activities and open
    workspace tasks for the agent's approved files. Nothing is created or
    changed here; links open the existing record.
    """
    today = today or timezone.localdate()
    horizon = today + timedelta(days=horizon_days)
    earliest = today - timedelta(days=60)
    client = []
    file_items = []

    for item in action_items:
        if item['kind'] in CLIENT_FOLLOWUP_KINDS and not item.get('file_id'):
            client.append(item)
        elif item['kind'] == EVENT_CONDITION or (
            item['kind'] == EVENT_ACTIVITY and item.get('file_id')
        ):
            file_items.append(item)

    files = _followup_files(agent.user)
    for transaction_file in files:
        date_rows = list(CONDITION_DATE_FIELDS) + [
            ('close_date', 'Closing date', 'closing'),
            ('possession_date', 'Possession date', 'possession'),
        ]
        for field, label, kind_key in date_rows:
            due = getattr(transaction_file, field, None)
            if field in {name for name, _, _ in CONDITION_DATE_FIELDS} \
                    and not agent.notify_condition_reminders:
                continue
            if due is None or due > horizon or due < earliest:
                continue
            if field in {name for name, _, _ in CONDITION_DATE_FIELDS} and any(
                item['kind'] == EVENT_CONDITION
                and item.get('source_id') == transaction_file.pk
                and item.get('condition_field', 'condition_removal_date') == field
                and item['due_date'] == due
                for item in file_items
            ):
                continue
            display_label = label
            if field == 'other_condition_date':
                custom = (getattr(transaction_file, 'other_condition_text', '') or '').strip()
                if custom:
                    display_label = custom
            key = f'file_{kind_key}:{transaction_file.pk}:{due.isoformat()}'
            file_items.append({
                'kind': 'condition' if field in {name for name, _, _ in CONDITION_DATE_FIELDS} else kind_key,
                'kind_label': display_label,
                'key': key,
                'title': f'{display_label} — {transaction_file.address}',
                'detail': transaction_file.file_label,
                'due_date': due,
                'url': f'/my-files/{transaction_file.pk}/',
                'overdue': due < today,
                'postponed': False,
                'condition_field': field,
            })
        if agent.notify_condition_reminders:
            for condition in transaction_file.conditions.all():
                if condition.actual_removal_date:
                    continue
                due = condition.effective_deadline
                if due is None or due > horizon or due < earliest:
                    continue
                key = f'file_condition:{transaction_file.pk}:{condition.pk}:{due.isoformat()}'
                if any(item.get('key') == key for item in file_items):
                    continue
                file_items.append({
                    'kind': 'condition',
                    'kind_label': condition.display_name,
                    'key': key,
                    'title': f'{condition.display_name} — {transaction_file.address}',
                    'detail': transaction_file.file_label,
                    'due_date': due,
                    'url': f'/my-files/{transaction_file.pk}/',
                    'overdue': due < today,
                    'postponed': False,
                    'condition_field': 'file_condition',
                    'condition_id': condition.pk,
                })

    from transactions.models import WorkspaceTask

    tasks = WorkspaceTask.objects.filter(
        file__in=files.filter(review_status='approved'),
        status__in=['pending', 'in_review'],
        due_date__isnull=False,
        due_date__gte=earliest,
        due_date__lte=horizon,
    ).select_related('file').order_by('due_date', 'pk')
    for task in tasks:
        file_items.append({
            'kind': 'file_task',
            'kind_label': 'File task',
            'key': f'workspace_task:{task.pk}:{task.due_date.isoformat()}',
            'title': task.name,
            'detail': f'{task.file.file_number} · {task.file.address}',
            'due_date': task.due_date,
            'url': f'/my-files/{task.file_id}/',
            'overdue': task.due_date < today,
            'postponed': False,
        })

    def sort_key(item):
        return (item['due_date'], EVENT_ORDER.get(item['kind'], 90), item['title'])

    client.sort(key=sort_key)
    file_items.sort(key=sort_key)
    return {'client': client, 'file': file_items}


def _matches_today(value, today):
    return value is not None and (value.month, value.day) == (today.month, today.day)


def _contact_birthdays_today(files, today):
    events = []
    seen = set()
    links = FileContact.objects.filter(file__in=files).select_related(
        'contact', 'file',
    ).order_by('pk')
    for link in links:
        dob = link.contact.dob
        if not _matches_today(dob, today) or link.contact_id in seen:
            continue
        seen.add(link.contact_id)
        events.append(_event(
            EVENT_BIRTHDAY,
            today,
            f'{link.contact.display_name} — birthday',
            f'Contact on {link.file.file_number} · {link.file.address}',
            f'/files/{link.file_id}/',
        ))
    return events


def _home_anniversaries_today(files, today):
    return [
        event for event in _home_anniversary_events(files, today.year, today.month)
        if event['date'].day == today.day
    ]


def today_events_for_agent(agent, on_date=None):
    """A private daily digest for one agent.

    Uses the same action items as the portal so condition deadlines, CRM
    activities and follow-ups are not duplicated or omitted from email.
    """
    today = on_date or timezone.localdate()
    if not agent.email_reminders:
        return []
    events = []
    for item in agent_action_items(agent, today=today, horizon_days=0):
        if item['due_date'] != today:
            continue
        events.append({
            'kind': item['kind'],
            'kind_label': item['kind_label'],
            'date': item['due_date'],
            'title': item['title'],
            'detail': item['detail'],
            'url': item['url'],
        })
    if agent.notify_work_anniversaries and _matches_today(agent.date_joined_cb, today):
        events.append(_event(
            EVENT_WORK_ANNIVERSARY, today,
            f'{agent.full_name} — CB Elite anniversary',
            f'Joined {agent.date_joined_cb:%B %Y}',
        ))
    events.sort(key=lambda event: (EVENT_ORDER.get(event['kind'], 99), event['title']))
    return events


def today_events_for_admin(on_date=None):
    """Brokerage-wide daily digest: agent milestones and client anniversaries."""
    today = on_date or timezone.localdate()
    profiles = AgentProfile.objects.select_related('user').filter(
        status='active', user__is_active=True,
    )
    files = list(
        TransactionFile.objects.filter(review_status='approved')
        .exclude(status__in=['void', 'cancelled'])
        .prefetch_related('file_contacts')
    )
    events = []
    for profile in profiles:
        if _matches_today(profile.dob, today):
            events.append(_event(
                EVENT_BIRTHDAY, today, f'{profile.full_name} — birthday', 'Agent birthday',
            ))
        if _matches_today(profile.date_joined_cb, today):
            events.append(_event(
                EVENT_WORK_ANNIVERSARY, today,
                f'{profile.full_name} — CB Elite anniversary',
                f'Joined {profile.date_joined_cb:%B %Y}',
            ))
        if profile.msc_renewal_month == today.month and profile.msc_renewal_day == today.day:
            events.append(_event(
                EVENT_MSC, today, f'{profile.full_name} — MSC renewal', 'MSC renewal date',
            ))
    events.extend(_contact_birthdays_today(files, today))
    events.extend(_home_anniversaries_today(files, today))
    events.sort(key=lambda event: (EVENT_ORDER.get(event['kind'], 99), event['title']))
    return events


def group_by_kind(events):
    groups = {kind: [] for kind in EVENT_LABELS}
    for event in events:
        groups.setdefault(event['kind'], []).append(event)
    return groups
