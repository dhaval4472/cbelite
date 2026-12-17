"""Google Calendar read-only display and reviewed Google Contacts imports.

No Google event data is persisted locally and no automatic background contact
sync runs. A Google Contacts import is staged into ``CrmImportBatch`` rows for
the agent to review before anything is written into their private CRM.
"""
import re
from calendar import monthrange
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from crm.models import CrmContact, CrmImportBatch, CrmImportRow
from integrations import google_api


# -- people parsing -------------------------------------------------------

def _first(value):
    return value[0] if value else {}


def _person_name(person):
    names = person.get('names') or []
    for entry in names:
        display = (entry.get('displayName') or '').strip()
        given = (entry.get('givenName') or '').strip()
        family = (entry.get('familyName') or '').strip()
        if display:
            return display
        if given or family:
            return f'{given} {family}'.strip()
    return ''


def _person_email(person):
    for entry in person.get('emailAddresses') or []:
        value = (entry.get('value') or '').strip().lower()
        if value:
            return value
    return ''


def _person_phone(person):
    for entry in person.get('phoneNumbers') or []:
        value = (entry.get('value') or '').strip()
        if value:
            return value
    return ''


def _person_address(person):
    for entry in person.get('addresses') or []:
        if any((entry.get(key) or '').strip() for key in (
            'streetAddress', 'city', 'region', 'postalCode', 'country',
        )):
            parts = [
                (entry.get('streetAddress') or '').strip(),
                (entry.get('city') or '').strip(),
                (entry.get('region') or '').strip(),
                (entry.get('postalCode') or '').strip(),
                (entry.get('country') or '').strip(),
            ]
            return ', '.join(part for part in parts if part)
    return ''


def _person_birthday(person):
    for entry in person.get('birthdays') or []:
        value = entry.get('date') or {}
        month, day = value.get('month'), value.get('day')
        if not month or not day:
            continue
        try:
            day = min(int(day), monthrange(2024, int(month))[1])
            # The CRM stores a real date; a missing year uses a leap-year
            # placeholder so 29 February is preserved, and display shows month/day.
            return date(int(value.get('year') or 2024), int(month), day).isoformat()
        except (TypeError, ValueError):
            continue
    return ''


def person_to_row_data(person):
    name = _person_name(person)
    email = _person_email(person)
    if not name:
        name = email.split('@')[0] if email else ''
    return {
        'name': name,
        'email': email,
        'phone': _person_phone(person),
        'address': _person_address(person),
        'birthday': _person_birthday(person),
        'google_resource_name': (person.get('resourceName') or '').strip(),
    }


def _normalise_name(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).casefold()


def find_duplicate(agent, data, seen_emails, seen_names):
    email = (data.get('email') or '').strip().lower()
    name_key = _normalise_name(data.get('name'))
    if email and email in seen_emails:
        return None, 'Duplicate email within this Google import.'
    if not email and name_key and name_key in seen_names:
        return None, 'Duplicate name within this Google import.'
    if email:
        existing = CrmContact.objects.filter(
            agent=agent, email__iexact=email,
        ).order_by('pk').first()
        if existing is not None:
            return existing, 'Existing CRM contact has the same email.'
    if name_key:
        existing = CrmContact.objects.filter(
            agent=agent, name__iexact=data.get('name'),
        ).order_by('pk').first()
        if existing is not None:
            return existing, 'Existing CRM contact has the same name.'
    return None, ''


def fetch_google_people(connection):
    """Fetch the connected account's Google Contacts without storing anything."""
    credentials = google_api.credentials_for(connection)
    return google_api.fetch_google_contacts(credentials)


def create_import_batch(connection, people, actor=None):
    """Stage fetched people for review. Does not modify CRM contacts yet."""
    agent = getattr(connection.user, 'agent_profile', None)
    if agent is None:
        raise ValueError('Only an agent can import Google Contacts.')
    batch = CrmImportBatch.objects.create(
        agent=agent, source='google_contacts', created_by=actor or connection.user,
    )
    seen_emails = set()
    seen_names = set()
    for person in people or []:
        if (person.get('metadata') or {}).get('deleted'):
            continue
        data = person_to_row_data(person)
        if not data['name'] and not data['email']:
            continue
        duplicate, reason = find_duplicate(
            agent, data, seen_emails, seen_names,
        )
        email = data['email'].lower()
        name_key = _normalise_name(data['name'])
        if email:
            seen_emails.add(email)
        if name_key:
            seen_names.add(name_key)
        action = 'skip' if (duplicate or reason) else 'import_new'
        CrmImportRow.objects.create(
            batch=batch,
            data=data,
            duplicate_of=duplicate,
            match_reason=reason,
            action=action,
        )
    return batch


@transaction.atomic
def apply_import_batch(batch, action_map=None, actor=None):
    """Apply the agent's reviewed choices. Manual values are never overwritten."""
    action_map = action_map or {}
    if batch.agent_id is None:
        raise ValueError('Import batch has no owner.')
    counts = {'created': 0, 'merged': 0, 'skipped': 0}
    for row in batch.rows.select_related('duplicate_of'):
        action = action_map.get(row.pk, row.action)
        if action not in dict(CrmImportRow.ACTION_CHOICES) or action == 'pending':
            action = 'skip'
        data = row.data or {}
        if action == 'skip':
            row.action = 'skip'
            row.save(update_fields=['action', 'updated_at'])
            counts['skipped'] += 1
            continue
        if action == 'merge_blank' and row.duplicate_of_id:
            contact = row.duplicate_of
            changed = set()
            for field, value in (
                ('name', data.get('name', '')),
                ('email', data.get('email', '')),
                ('phone', data.get('phone', '')),
                ('address', data.get('address', '')),
            ):
                if value and not getattr(contact, field):
                    setattr(contact, field, value)
                    changed.add(field)
            birthday = data.get('birthday')
            if birthday and contact.birthday is None:
                parsed = parse_date(birthday)
                if parsed:
                    contact.birthday = parsed
                    changed.add('birthday')
            if data.get('google_resource_name'):
                contact.google_resource_name = data['google_resource_name']
                changed.add('google_resource_name')
            contact.google_last_imported_at = timezone.now()
            changed.add('google_last_imported_at')
            contact.save(update_fields=sorted(changed) + ['updated_at'])
            row.action = 'merge_blank'
            row.imported_contact = contact
            row.save(update_fields=['action', 'imported_contact', 'updated_at'])
            counts['merged'] += 1
            continue

        birthday = parse_date(data.get('birthday') or '') or None
        contact = CrmContact.objects.create(
            agent=batch.agent,
            name=(data.get('name') or data.get('email') or 'Imported contact')[:150],
            email=(data.get('email') or '').strip().lower(),
            phone=data.get('phone', ''),
            address=data.get('address', ''),
            birthday=birthday,
            classification='lead',
            source='google_contacts',
            google_resource_name=data.get('google_resource_name', ''),
            google_last_imported_at=timezone.now(),
            created_by=actor or batch.created_by,
        )
        row.action = 'import_new'
        row.imported_contact = contact
        row.save(update_fields=['action', 'imported_contact', 'updated_at'])
        counts['created'] += 1

    batch.status = 'completed'
    batch.completed_at = timezone.now()
    batch.save(update_fields=['status', 'completed_at'])
    connection = getattr(batch.agent.user, 'calendar_connection', None)
    if connection is not None:
        connection.last_contacts_import_at = timezone.now()
        connection.save(update_fields=['last_contacts_import_at', 'updated_at'])
    return counts


# -- calendar read-only display ------------------------------------------

def _aware_event_time(value):
    if not value:
        return None, False
    if value.get('date'):
        parsed = parse_date(value['date'])
        if parsed is None:
            return None, True
        return timezone.make_aware(
            datetime.combine(parsed, time.min), timezone.get_current_timezone(),
        ), True
    parsed = parse_datetime(value.get('dateTime') or '')
    if parsed is None:
        return None, False
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return timezone.localtime(parsed), False


def normalise_calendar_event(event):
    start, all_day = _aware_event_time(event.get('start'))
    end, _ = _aware_event_time(event.get('end'))
    if start is None:
        return None
    return {
        'title': (event.get('summary') or 'Untitled event')[:255],
        'description': event.get('description') or '',
        'location': event.get('location') or '',
        'start': start,
        'end': end,
        'all_day': all_day,
        'status': event.get('status') or 'confirmed',
        'html_link': event.get('htmlLink') or '',
    }


def fetch_calendar_events_for_display(connection, start=None, end=None):
    """Fetch the agent's own calendar events read-only; nothing is stored."""
    credentials = google_api.credentials_for(connection)
    raw_events = google_api.fetch_calendar_events(
        credentials, connection.calendar_id, time_min=start, time_max=end,
    )
    events = []
    for event in raw_events:
        normalised = normalise_calendar_event(event)
        if normalised is not None and normalised['status'] != 'cancelled':
            events.append(normalised)
    return events


def disconnect_google_for_user(user):
    """Clear Google tokens for a user. No local event copies exist to remove."""
    connection = getattr(user, 'calendar_connection', None)
    if connection is None:
        return False
    connection.clear_tokens()
    connection.status = 'disconnected'
    connection.google_account_email = ''
    connection.last_error = ''
    connection.save()
    return True


# -- explicit user-confirmed calendar actions -----------------------------

def create_google_calendar_event(connection, event):
    """Create one event in the agent's Google Calendar (mocked in tests)."""
    credentials = google_api.credentials_for(connection)
    start = event['start']
    end = event['end']
    body = {
        'summary': event['title'],
        'description': event.get('description', ''),
        'location': event.get('location', ''),
        'start': start,
        'end': end,
    }
    return google_api.create_calendar_event(
        credentials, connection.calendar_id, body,
    )
