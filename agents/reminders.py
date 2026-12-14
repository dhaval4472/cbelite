"""Birthday, home-purchase anniversary and MSC reminder calculations.

All dates are derived from records the portal already owns. Nothing here sends
money or changes a transaction file; the functions only build read-only event
lists for dashboards and the daily email command.
"""
from calendar import monthrange
from datetime import date

from django.utils import timezone

from agents.models import AgentProfile
from contacts.models import FileContact
from transactions.models import TransactionFile
from transactions.services import files_for_user

EVENT_BIRTHDAY = 'birthday'
EVENT_WORK_ANNIVERSARY = 'work_anniversary'
EVENT_HOME_ANNIVERSARY = 'home_anniversary'
EVENT_MSC = 'msc_renewal'

EVENT_LABELS = {
    EVENT_BIRTHDAY: 'Birthday',
    EVENT_WORK_ANNIVERSARY: 'Work anniversary',
    EVENT_HOME_ANNIVERSARY: 'Home purchase anniversary',
    EVENT_MSC: 'MSC renewal',
}
EVENT_ORDER = {
    EVENT_BIRTHDAY: 0,
    EVENT_WORK_ANNIVERSARY: 1,
    EVENT_HOME_ANNIVERSARY: 2,
    EVENT_MSC: 3,
}


def _date_in_year(value, year, month):
    """Return the same month/day in ``year``, clamping 29 February."""
    if value is None:
        return None
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def _scope_files(user):
    if user.role == 'admin':
        return TransactionFile.objects.filter(review_status='approved')
    return files_for_user(user).filter(review_status='approved')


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
    events.sort(key=lambda event: (
        event['date'], EVENT_ORDER.get(event['kind'], 99), event['title'],
    ))
    return events


def month_event_counts(events):
    counts = {kind: 0 for kind in EVENT_LABELS}
    for event in events:
        counts[event['kind']] = counts.get(event['kind'], 0) + 1
    return counts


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
    """A private daily digest for one agent. Their own birthday is not emailed."""
    today = on_date or timezone.localdate()
    if not agent.email_reminders:
        return []
    files = list(files_for_user(agent.user).filter(review_status='approved').prefetch_related('file_contacts'))
    events = []
    if agent.notify_birthdays:
        events.extend(_contact_birthdays_today(files, today))
    if agent.notify_home_anniversaries:
        events.extend(_home_anniversaries_today(files, today))
    if agent.notify_msc_renewals and agent.msc_renewal_month == today.month \
            and agent.msc_renewal_day == today.day:
        events.append(_event(
            EVENT_MSC, today, f'{agent.full_name} — MSC renewal', 'MSC renewal date',
        ))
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
    files = list(TransactionFile.objects.filter(
        review_status='approved',
    ).prefetch_related('file_contacts'))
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
