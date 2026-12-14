"""Google Contacts and two-way Calendar synchronisation.

Policy:
* Portal edits win. When both sides changed, the portal version is pushed to
  Google and the conflicting Google version is kept in a review queue.
* Google deletions are explicit cancellations; the sync does not silently
  recreate the event unless the portal source itself changed.
* Contacts imports fill blank fields only. They never change a login email and
  never overwrite a manually entered value.
* Imported calendar events remain private to the connected user.
"""
import json
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from agents.models import AgentProfile
from contacts.models import Contact
from crm.models import CrmActivity
from integrations import google_api
from integrations.models import CalendarConflict, CalendarEventLink
from integrations.google_api import SyncTokenExpired
from transactions.services import files_for_user


# -- contacts -------------------------------------------------------------

def _first(value):
    return value[0] if value else {}


def _person_name(person):
    names = person.get('names') or []
    for entry in names:
        display = (entry.get('displayName') or '').strip()
        given = (entry.get('givenName') or '').strip()
        family = (entry.get('familyName') or '').strip()
        if display:
            return display, given, family
        if given or family:
            return f'{given} {family}'.strip(), given, family
    return '', '', ''


def _person_email(person):
    emails = person.get('emailAddresses') or []
    for entry in emails:
        value = (entry.get('value') or '').strip().lower()
        if value:
            return value
    return ''


def _person_phone(person):
    phones = person.get('phoneNumbers') or []
    for entry in phones:
        value = (entry.get('value') or '').strip()
        if value:
            return value
    return ''


def _person_company(person):
    organizations = person.get('organizations') or []
    for entry in organizations:
        value = (entry.get('name') or '').strip()
        if value:
            return value
    return ''


def _person_address(person):
    addresses = person.get('addresses') or []
    for entry in addresses:
        if any((entry.get(key) or '').strip() for key in (
            'streetAddress', 'city', 'region', 'postalCode', 'country',
        )):
            return entry
    return {}


def _person_birthday(person):
    """Return ``(date, year_known)``. Google often omits the birth year."""
    for entry in person.get('birthdays') or []:
        value = entry.get('date') or {}
        month, day = value.get('month'), value.get('day')
        if not month or not day:
            continue
        year = value.get('year') or 1900
        try:
            day = min(int(day), monthrange(int(year), int(month))[1])
            return date(int(year), int(month), day), bool(value.get('year'))
        except (TypeError, ValueError):
            continue
    return None, False


def _fill_if_blank(instance, field, value, changed):
    if value and not getattr(instance, field):
        setattr(instance, field, value)
        changed.add(field)


def _apply_person_to_agent(profile, person, now):
    """Fill blank agent-profile fields. The login email is never touched."""
    changed = set()
    display, given, family = _person_name(person)
    if display and not (given or family):
        parts = display.split()
        given = parts[0] if parts else ''
        family = ' '.join(parts[1:]) if len(parts) > 1 else ''
    _fill_if_blank(profile, 'first_name', given, changed)
    _fill_if_blank(profile, 'last_name', family, changed)
    phone = _person_phone(person)
    _fill_if_blank(profile, 'cell_phone', phone, changed)
    address = _person_address(person)
    _fill_if_blank(profile, 'address', address.get('streetAddress', '').strip(), changed)
    _fill_if_blank(profile, 'city', address.get('city', '').strip(), changed)
    _fill_if_blank(profile, 'postal_code', address.get('postalCode', '').strip(), changed)
    birthday, year_known = _person_birthday(person)
    # A month/day-only Google birthday is stored on client contacts, but not as
    # an agent's date of birth: a placeholder year would misrepresent the record.
    if birthday and year_known and profile.dob is None:
        profile.dob = birthday
        changed.add('dob')
    resource = (person.get('resourceName') or '').strip()
    if resource:
        profile.google_resource_name = resource
        changed.add('google_resource_name')
    profile.last_synced_at = now
    changed.add('last_synced_at')
    if changed:
        profile.save(update_fields=sorted(changed))
        return True
    return False


def _apply_person_to_contact(contact, person, now, is_new=False):
    """Fill blank contact fields, preserving every manually entered value."""
    changed = set()
    display, given, family = _person_name(person)
    _fill_if_blank(contact, 'first_name', given, changed)
    _fill_if_blank(contact, 'last_name', family, changed)
    if not (contact.first_name or contact.last_name) and display:
        parts = display.split()
        if parts:
            contact.first_name = parts[0]
            contact.last_name = ' '.join(parts[1:])
            changed.update({'first_name', 'last_name'})
    _fill_if_blank(contact, 'company', _person_company(person), changed)
    _fill_if_blank(contact, 'phone', _person_phone(person), changed)
    address = _person_address(person)
    _fill_if_blank(contact, 'address', address.get('streetAddress', '').strip(), changed)
    _fill_if_blank(contact, 'city', address.get('city', '').strip(), changed)
    _fill_if_blank(contact, 'province', address.get('region', '').strip(), changed)
    _fill_if_blank(contact, 'postal_code', address.get('postalCode', '').strip(), changed)
    _fill_if_blank(contact, 'country', address.get('country', '').strip(), changed)
    birthday, year_known = _person_birthday(person)
    if birthday and contact.dob is None:
        contact.dob = birthday
        contact.dob_year_known = year_known
        changed.update({'dob', 'dob_year_known'})
    resource = (person.get('resourceName') or '').strip()
    if resource:
        contact.google_resource_name = resource
        changed.add('google_resource_name')
    contact.last_synced_at = now
    changed.add('last_synced_at')
    if changed:
        contact.save(update_fields=sorted(changed))
        return True
    return False


def sync_contacts(connection, people=None, next_sync_token=None):
    """Import Google Contacts, filling blank fields only.

    ``people`` is accepted as an explicit list for tests; when omitted the
    People API is called with the saved sync token.
    """
    from_api = people is None
    if from_api:
        credentials = google_api.credentials_for(connection)
        token = connection.contacts_sync_token
        try:
            people, next_sync_token = google_api.fetch_google_contacts(
                credentials, token,
            )
        except SyncTokenExpired:
            people, next_sync_token = google_api.fetch_google_contacts(
                credentials, '',
            )
    now = timezone.now()
    counts = {
        'people': 0, 'created': 0, 'updated': 0, 'skipped': 0,
        'agent_profiles': 0,
    }
    seen = set()
    for person in people or []:
        metadata = person.get('metadata') or {}
        if metadata.get('deleted'):
            counts['skipped'] += 1
            continue
        email = _person_email(person)
        if not email or email in seen:
            counts['skipped'] += 1
            continue
        seen.add(email)
        counts['people'] += 1

        profile = AgentProfile.objects.select_related('user').filter(
            user__email__iexact=email,
        ).first()
        if profile is not None:
            if _apply_person_to_agent(profile, person, now):
                counts['agent_profiles'] += 1

        contact = Contact.objects.filter(email__iexact=email).order_by('pk').first()
        if contact is None:
            display, given, family = _person_name(person)
            address = _person_address(person)
            birthday, year_known = _person_birthday(person)
            contact = Contact(
                first_name=given or (display.split()[0] if display else ''),
                last_name=family or (' '.join(display.split()[1:]) if display else ''),
                company=_person_company(person),
                address=address.get('streetAddress', '').strip(),
                city=address.get('city', '').strip(),
                province=address.get('region', '').strip(),
                postal_code=address.get('postalCode', '').strip(),
                country=address.get('country', '').strip(),
                phone=_person_phone(person),
                email=email,
                dob=birthday,
                dob_year_known=year_known if birthday else True,
                google_resource_name=(person.get('resourceName') or '').strip(),
                last_synced_at=now,
                imported_by=connection.user,
            )
            contact.save()
            counts['created'] += 1
        else:
            if _apply_person_to_contact(contact, person, now):
                counts['updated'] += 1

    connection.contacts_sync_token = (
        next_sync_token or '' if from_api
        else next_sync_token or connection.contacts_sync_token
    )
    connection.last_contacts_sync_at = now
    connection.status = 'connected'
    connection.last_error = ''
    connection.save(update_fields=[
        'contacts_sync_token', 'last_contacts_sync_at', 'status',
        'last_error', 'updated_at',
    ])
    return counts


def sync_workspace_directory(connection, users=None):
    """Fill agent profiles from the optional Workspace directory."""
    if users is None:
        users = google_api.workspace_directory_users()
    now = timezone.now()
    counts = {'users': 0, 'updated': 0, 'skipped': 0}
    for user in users or []:
        email = (user.get('primaryEmail') or '').strip().lower()
        if not email:
            counts['skipped'] += 1
            continue
        profile = AgentProfile.objects.select_related('user').filter(
            user__email__iexact=email,
        ).first()
        if profile is None:
            counts['skipped'] += 1
            continue
        name = user.get('name') or {}
        display = (name.get('fullName') or '').strip()
        given = (name.get('givenName') or '').strip()
        family = (name.get('familyName') or '').strip()
        person = {
            'names': [{
                'displayName': display, 'givenName': given, 'familyName': family,
            }],
            'phoneNumbers': [
                {'value': phone.get('value', '')}
                for phone in (user.get('phones') or [])
            ],
            'addresses': [
                {
                    'streetAddress': location.get('streetAddress', ''),
                    'city': location.get('city', ''),
                    'postalCode': location.get('postalCode', ''),
                }
                for location in (user.get('locations') or [])
            ],
            'resourceName': f"people/{user.get('id', '')}",
        }
        if _apply_person_to_agent(profile, person, now):
            counts['updated'] += 1
        counts['users'] += 1
    connection.last_contacts_sync_at = now
    connection.save(update_fields=['last_contacts_sync_at', 'updated_at'])
    return counts


# -- calendar -------------------------------------------------------------

def _next_occurrence(month, day, today):
    if not month or not day:
        return None
    year = today.year
    candidate = date(year, month, min(day, monthrange(year, month)[1]))
    if candidate < today:
        year += 1
        candidate = date(year, month, min(day, monthrange(year, month)[1]))
    return candidate


def _local_start(value):
    return timezone.make_aware(
        datetime.combine(value, time.min), timezone.get_current_timezone(),
    )


def _local_event(kind, local_id, title, when, description='', location=''):
    if when is None:
        return None
    start = _local_start(when)
    return {
        'kind': kind,
        'id': local_id,
        'title': title[:255],
        'description': description,
        'location': location[:255],
        'start': start,
        'end': start + timedelta(days=1),
        'all_day': True,
        'status': 'confirmed',
    }


def build_local_events(connection, today=None):
    """Build the portal-side event map for one connected agent.

    Returns a dictionary keyed by ``(local_kind, local_id)``. Recurring events
    point at their next occurrence instead of duplicating every past year.
    """
    today = today or timezone.localdate()
    profile = getattr(connection.user, 'agent_profile', None)
    if profile is None:
        return {}
    events = {}

    def add(event):
        if event is not None:
            events[(event['kind'], event['id'])] = event

    dob = _next_occurrence(
        profile.dob.month, profile.dob.day, today,
    ) if profile.dob else None
    add(_local_event(
        'birthday', f'agent:{profile.pk}:birthday',
        f"{profile.full_name}'s birthday", dob,
        description='Birthday from the CB Elite portal.',
    ))
    joined = _next_occurrence(
        profile.date_joined_cb.month, profile.date_joined_cb.day, today,
    ) if profile.date_joined_cb else None
    add(_local_event(
        'work_anniversary', f'agent:{profile.pk}:work',
        f"{profile.full_name} — CB Elite anniversary", joined,
        description=f'Joined CB Elite {profile.date_joined_cb:%B %Y}.' if profile.date_joined_cb else '',
    ))
    msc_date = _next_occurrence(
        profile.msc_renewal_month, profile.msc_renewal_day, today,
    ) if profile.msc_renewal_month and profile.msc_renewal_day else None
    add(_local_event(
        'msc_renewal', f'agent:{profile.pk}:msc',
        f"{profile.full_name} — MSC renewal", msc_date,
        description='MSC renewal date from the CB Elite portal.',
    ))

    files = list(files_for_user(connection.user).filter(
        review_status='approved',
    ).select_related('agent').prefetch_related('file_contacts'))
    contact_ids = set()
    for transaction_file in files:
        if transaction_file.representation in {'buyer', 'dual'} \
                and transaction_file.possession_date:
            anniversary = _next_occurrence(
                transaction_file.possession_date.month,
                transaction_file.possession_date.day, today,
            )
            buyers = [
                link.snapshot_display_name for link in transaction_file.file_contacts.all()
                if link.role == 'buyer'
            ]
            add(_local_event(
                'home_anniversary', f'file:{transaction_file.pk}:home',
                f'Home purchase anniversary — {transaction_file.address}', anniversary,
                description=(
                    'Buyer: ' + ', '.join(buyers)
                    if buyers else 'Buyer contact not recorded.'
                ),
                location=transaction_file.city,
            ))
        if transaction_file.close_date:
            add(_local_event(
                'file_milestone', f'file:{transaction_file.pk}:close',
                f'File closed — {transaction_file.address}',
                transaction_file.close_date,
                description=f'File {transaction_file.file_number} close date.',
                location=transaction_file.city,
            ))
        for link in transaction_file.file_contacts.all():
            if link.contact_id:
                contact_ids.add(link.contact_id)

    for contact in Contact.objects.filter(pk__in=contact_ids, dob__isnull=False):
        birthday = _next_occurrence(contact.dob.month, contact.dob.day, today)
        add(_local_event(
            'birthday', f'contact:{contact.pk}',
            f'{contact.display_name} — birthday', birthday,
            description=f'Contact birthday from the CB Elite portal.',
        ))

    activities = CrmActivity.objects.filter(
        agent=profile, completed_on__isnull=True, due_date__isnull=False,
    ).select_related('lead')
    for activity in activities:
        add(_local_event(
            'crm_activity', f'activity:{activity.pk}',
            activity.subject, activity.due_date,
            description=activity.notes,
        ))
    return events


def _utc_iso(value):
    """Canonical UTC timestamp so SQLite round-trips compare equal."""
    if not value:
        return ''
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value.astimezone(dt_timezone.utc).isoformat()


def _state_from_local_event(event):
    return {
        'title': event['title'],
        'description': event.get('description', ''),
        'location': event.get('location', ''),
        'start': _utc_iso(event['start']),
        'end': _utc_iso(event.get('end')),
        'all_day': bool(event.get('all_day', True)),
        'status': event.get('status', 'confirmed'),
    }


def _state_from_link(link):
    return {
        'title': link.title,
        'description': link.description,
        'location': link.location,
        'start': _utc_iso(link.start),
        'end': _utc_iso(link.end),
        'all_day': link.all_day,
        'status': link.status,
    }


def _google_datetime(value):
    if not value:
        return None, False
    if value.get('date'):
        parsed = parse_date(value['date'])
        if parsed is None:
            return None, True
        return _local_start(parsed), True
    raw = value.get('dateTime')
    parsed = parse_datetime(raw) if raw else None
    if parsed is None:
        return None, False
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed, False


def _state_from_google_event(event):
    start, all_day = _google_datetime(event.get('start'))
    end, _ = _google_datetime(event.get('end'))
    if start is None:
        return None
    return {
        'title': (event.get('summary') or 'Untitled event')[:255],
        'description': event.get('description') or '',
        'location': (event.get('location') or '')[:255],
        'start': _utc_iso(start),
        'end': _utc_iso(end),
        'all_day': all_day,
        'status': 'cancelled' if event.get('status') == 'cancelled' else 'confirmed',
    }


def _canonical(state):
    return json.dumps(state or {}, sort_keys=True, separators=(',', ':'))


def _google_body(state):
    start = datetime.fromisoformat(state['start'])
    if state.get('all_day'):
        # Convert back to the brokerage timezone before taking the calendar
        # date; UTC midnight can fall on the previous local day.
        start_date = timezone.localtime(start).date()
        end = datetime.fromisoformat(state['end']) if state.get('end') else start
        end_date = timezone.localtime(end).date()
        if end_date <= start_date:
            end_date = start_date + timedelta(days=1)
        return {
            'summary': state['title'],
            'description': state.get('description', ''),
            'location': state.get('location', ''),
            'start': {'date': start_date.isoformat()},
            'end': {'date': end_date.isoformat()},
        }
    return {
        'summary': state['title'],
        'description': state.get('description', ''),
        'location': state.get('location', ''),
        'start': {'dateTime': state['start']},
        'end': {'dateTime': state.get('end') or state['start']},
    }


def _create_google_event(service, calendar_id, state):
    return service.events().insert(
        calendarId=calendar_id or 'primary', body=_google_body(state),
    ).execute()


def _update_google_event(service, calendar_id, event_id, state):
    from googleapiclient.errors import HttpError

    try:
        return service.events().update(
            calendarId=calendar_id or 'primary', eventId=event_id,
            body=_google_body(state),
        ).execute()
    except HttpError as error:
        status = getattr(getattr(error, 'resp', None), 'status', None)
        if status in {404, 410}:
            return _create_google_event(service, calendar_id, state)
        raise


def _delete_google_event(service, calendar_id, event_id):
    if not service or not event_id:
        return False
    from googleapiclient.errors import HttpError

    try:
        service.events().delete(
            calendarId=calendar_id or 'primary', eventId=event_id,
        ).execute()
        return True
    except HttpError as error:
        status = getattr(getattr(error, 'resp', None), 'status', None)
        if status in {404, 410}:
            return True
        raise


def _apply_state_to_link(link, state):
    link.title = state['title']
    link.description = state.get('description', '')
    link.location = state.get('location', '')
    link.start = datetime.fromisoformat(state['start'])
    link.end = datetime.fromisoformat(state['end']) if state.get('end') else None
    link.all_day = bool(state.get('all_day', True))
    link.status = state.get('status', 'confirmed')


def _push_local(link, state, service, calendar_id, now):
    """Create/update the Google event and store the portal version."""
    response = {}
    if service is not None:
        if link.google_event_id and not link.google_deleted_at:
            response = _update_google_event(
                service, calendar_id, link.google_event_id, state,
            )
        else:
            response = _create_google_event(service, calendar_id, state)
    _apply_state_to_link(link, state)
    # Preserve an imported event's Google origin so later Google edits remain
    # two-way after the agent edits it once in the portal.
    if not link.pk:
        link.origin = 'portal'
    link.status = 'confirmed'
    link.cancelled_at = None
    link.google_deleted_at = None
    link.google_event_id = (response or {}).get('id', link.google_event_id)
    link.etag = (response or {}).get('etag', '') or link.etag
    link.local_version = _canonical(state)
    link.google_version = _canonical(state) if service is not None else ''
    link.last_synced_at = now
    link.last_local_edit_at = link.last_local_edit_at or now
    link.save()
    return link


def _update_from_google(link, state, event, now):
    _apply_state_to_link(link, state)
    link.origin = 'google'
    link.etag = event.get('etag', '') or link.etag
    link.last_google_edit_at = now
    link.last_synced_at = now
    link.local_version = _canonical(state)
    link.google_version = _canonical(state)
    link.save()
    return link


def _record_conflict(link, local_state, google_state, now):
    conflict = CalendarConflict.objects.filter(
        event=link, reviewed_at__isnull=True,
    ).order_by('-pk').first()
    if conflict is None:
        conflict = CalendarConflict(
            connection=link.connection, user=link.user, event=link,
        )
    conflict.detected_at = now
    conflict.local_snapshot = json.dumps(local_state or {}, sort_keys=True)
    conflict.google_snapshot = json.dumps(google_state or {}, sort_keys=True)
    conflict.resolution = 'portal_wins'
    conflict.resolved_at = now
    conflict.save()
    return conflict


def _cancel_link(link, now, google_service=None, calendar_id='primary',
                 from_google=False):
    if google_service and link.google_event_id and not link.google_deleted_at:
        _delete_google_event(google_service, calendar_id, link.google_event_id)
    link.status = 'cancelled'
    link.cancelled_at = now
    if from_google:
        link.google_deleted_at = now
    link.last_synced_at = now
    link.save()
    return link


def _sync_link(link, local_event, google_state, google_seen, service,
               calendar_id, now, google_event=None):
    """Reconcile one link. Returns a result label for the sync summary."""
    is_google_event = link.local_kind == 'google_event'
    if is_google_event:
        current_local = _state_from_link(link)
        local_exists = True
        local_changed = _canonical(current_local) != (link.local_version or '')
    else:
        current_local = _state_from_local_event(local_event) if local_event else None
        local_exists = local_event is not None
        local_changed = bool(
            local_exists and _canonical(current_local) != (link.local_version or '')
        )
        if local_exists and not link.google_event_id:
            # A locally-created link whose first push did not reach Google.
            local_changed = True

    google_changed = False
    if google_seen:
        if google_state is None:
            google_changed = True
        else:
            google_changed = _canonical(google_state) != (link.google_version or '')

    if link.status == 'cancelled':
        # Retry a portal cancellation that could not reach Google earlier.
        if link.google_event_id and not link.google_deleted_at and service is not None:
            _delete_google_event(service, calendar_id, link.google_event_id)
            link.google_deleted_at = now
            link.save(update_fields=['google_deleted_at', 'updated_at'])
        if is_google_event:
            return 'cancelled'
        if local_exists and local_changed:
            # A portal source was edited after cancellation (for example a CRM
            # activity was reopened). An explicit local edit may recreate it.
            return 'created' if _push_local(
                link, current_local, service, calendar_id, now,
            ) else 'unchanged'
        return 'unchanged'

    if google_seen and google_state is None:
        # The event was deleted in Google. Treat it as a cancellation, not a
        # reason to silently recreate the same event.
        if local_changed:
            _push_local(link, current_local, service, calendar_id, now)
            return 'created'
        _cancel_link(link, now, service, calendar_id, from_google=True)
        return 'cancelled'

    if not local_exists and not is_google_event:
        _cancel_link(link, now, service, calendar_id)
        return 'cancelled'

    if google_changed and local_changed:
        if _canonical(current_local) == _canonical(google_state):
            link.local_version = _canonical(current_local)
            link.google_version = _canonical(google_state)
            link.last_synced_at = now
            link.save()
            return 'unchanged'
        _record_conflict(link, current_local, google_state, now)
        _push_local(link, current_local, service, calendar_id, now)
        return 'conflicts'

    if local_changed:
        _push_local(link, current_local, service, calendar_id, now)
        return 'updated'

    if google_changed:
        if is_google_event or link.origin == 'google':
            _update_from_google(link, google_state, google_event or {}, now)
            return 'updated'
        # A portal-generated event changed in Google. The portal remains the
        # source of truth; keep the Google version in the review queue.
        _record_conflict(link, current_local, google_state, now)
        _push_local(link, current_local, service, calendar_id, now)
        return 'conflicts'

    link.last_synced_at = now
    link.save(update_fields=['last_synced_at'])
    return 'unchanged'


def sync_calendar(connection, calendar_service=None, events=None,
                  sync_token=None, full_sync=None, today=None):
    """Two-way calendar sync for one connection.

    ``events`` and ``calendar_service`` are injectable for tests. When events
    are supplied, a complete snapshot is assumed unless ``full_sync=False``.
    """
    from_api = events is None
    if from_api:
        credentials = google_api.credentials_for(connection)
        service = calendar_service or google_api.calendar_service(credentials)
        token = '' if full_sync else connection.calendar_sync_token
        try:
            events, next_token = google_api.fetch_google_events(
                credentials, connection.calendar_id, token,
            )
            if full_sync is None:
                full_sync = not bool(token)
        except SyncTokenExpired:
            events, next_token = google_api.fetch_google_events(
                credentials, connection.calendar_id, '',
            )
            full_sync = True
    else:
        service = calendar_service
        next_token = sync_token if sync_token is not None else connection.calendar_sync_token
        if full_sync is None:
            full_sync = True

    today = today or timezone.localdate()
    now = timezone.now()
    local_map = build_local_events(connection, today)
    google_by_id = {
        event.get('id'): event for event in (events or []) if event.get('id')
    }
    counts = {
        'imported': 0, 'created': 0, 'updated': 0, 'cancelled': 0,
        'conflicts': 0, 'unchanged': 0,
    }
    seen_local = set()
    links = list(CalendarEventLink.objects.filter(connection=connection))
    linked_local = {(link.local_kind, link.local_id) for link in links}

    for link in links:
        if link.local_kind == 'google_event':
            local_event = None
        else:
            local_event = local_map.get((link.local_kind, link.local_id))
        google_event = google_by_id.get(link.google_event_id) if link.google_event_id else None
        google_seen = bool(
            (link.google_event_id and link.google_event_id in google_by_id)
            or (full_sync and link.google_event_id)
        )
        google_state = (
            _state_from_google_event(google_event)
            if google_event and google_event.get('status') != 'cancelled' else None
        )
        if google_event and google_event.get('status') == 'cancelled':
            google_seen = True
            google_state = None
        result = _sync_link(
            link, local_event, google_state, google_seen, service,
            connection.calendar_id, now, google_event=google_event,
        )
        counts[result] = counts.get(result, 0) + 1
        if local_event is not None:
            seen_local.add((link.local_kind, link.local_id))

    # Import Google-created events that have no local link yet.
    for google_id, event in google_by_id.items():
        if event.get('status') == 'cancelled':
            continue
        if CalendarEventLink.objects.filter(
            connection=connection, google_event_id=google_id,
        ).exists():
            continue
        state = _state_from_google_event(event)
        if state is None:
            continue
        link = CalendarEventLink(
            connection=connection,
            user=connection.user,
            local_kind='google_event',
            local_id=google_id,
            origin='google',
            google_event_id=google_id,
            etag=event.get('etag', ''),
            local_version=_canonical(state),
            google_version=_canonical(state),
            last_synced_at=now,
            last_google_edit_at=now,
        )
        _apply_state_to_link(link, state)
        link.save()
        counts['imported'] += 1

    # Create links for new portal events and push them to Google.
    for key, event in local_map.items():
        if key in linked_local or key in seen_local:
            continue
        state = _state_from_local_event(event)
        link = CalendarEventLink(
            connection=connection,
            user=connection.user,
            local_kind=event['kind'],
            local_id=event['id'],
            origin='portal',
            local_version=_canonical(state),
            google_version='',
            last_synced_at=now,
        )
        _apply_state_to_link(link, state)
        link.save()
        if service is not None:
            _push_local(link, state, service, connection.calendar_id, now)
            counts['created'] += 1
        else:
            counts['unchanged'] += 1

    connection.calendar_sync_token = (
        next_token or '' if from_api
        else next_token or connection.calendar_sync_token
    )
    connection.last_calendar_sync_at = now
    connection.status = 'connected'
    connection.last_error = ''
    connection.save(update_fields=[
        'calendar_sync_token', 'last_calendar_sync_at', 'status',
        'last_error', 'updated_at',
    ])
    return counts


def cancel_google_event(link):
    """Mark one portal-cancelled event and delete its Google copy now.

    The local cancellation is saved even if Google is temporarily unavailable;
    the scheduled sync retries the deletion.
    """
    now = timezone.now()
    error = None
    if link.google_event_id and link.connection.is_connected:
        try:
            credentials = google_api.credentials_for(link.connection)
            service = google_api.calendar_service(credentials)
            _delete_google_event(
                service, link.connection.calendar_id, link.google_event_id,
            )
        except Exception as exc:  # noqa: BLE001 - retried by the scheduled sync
            error = exc
    link.status = 'cancelled'
    link.cancelled_at = now
    link.last_local_edit_at = now
    link.save()
    if error is not None:
        raise error
    return link


def disconnect_google_for_user(user):
    """Remove a user's Google connection and private local calendar copies.

    Used when an agent is permanently closed. The caller writes the audit entry.
    """
    from integrations.models import CalendarConflict, CalendarConnection

    connection = getattr(user, 'calendar_connection', None)
    if connection is None:
        return False
    CalendarConflict.objects.filter(connection=connection).delete()
    CalendarEventLink.objects.filter(connection=connection).delete()
    connection.clear_tokens()
    connection.status = 'disconnected'
    connection.google_account_email = ''
    connection.last_error = ''
    connection.save()
    return True


def sync_connection(connection, full_sync=False, include_contacts=True,
                    include_calendar=True):
    """Run both syncs for one connection, keeping partial success visible."""
    results = {'contacts': None, 'calendar': None, 'errors': []}
    scopes = connection.scope_list
    if include_contacts and any('contacts' in scope for scope in scopes):
        try:
            results['contacts'] = sync_contacts(connection)
        except Exception as error:  # noqa: BLE001 - report, never leak tokens
            results['errors'].append(f'Contacts: {error}')
    if include_calendar and any('calendar' in scope for scope in scopes):
        try:
            results['calendar'] = sync_calendar(connection, full_sync=full_sync)
        except Exception as error:  # noqa: BLE001
            results['errors'].append(f'Calendar: {error}')
    if results['errors']:
        connection.mark_error('; '.join(results['errors']))
    elif connection.status != 'connected':
        connection.mark_connected()
    return results
