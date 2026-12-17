"""Explicit calendar actions: local .ics preparation or confirmed Google add.

No background sync exists. An event is created only after the agent confirms
event details. Repeated confirmation of the same source key is idempotent, and
changing/deleting a portal date never edits or removes an existing event.
"""
from datetime import datetime, time, timedelta
from urllib.parse import quote

from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import AuditLog
from integrations import services as google_services
from integrations.models import CalendarAction


class CalendarActionError(Exception):
    """Readable calendar-action failure that never contains tokens."""


def _google_ready(user):
    connection = getattr(user, 'calendar_connection', None)
    if connection is None or not connection.is_connected:
        return False, (
            'Google Calendar is not connected. Portal reminders still work; '
            'you can download a calendar (.ics) file or connect Google later.'
        )
    if not connection.has_calendar_write_scope:
        return False, (
            'Your existing Google connection is read-only and cannot create events. '
            'Reconnect Google and grant the optional Calendar event permission, or '
            'download a calendar (.ics) file instead.'
        )
    if not google_services.google_api.google_configured():
        return False, (
            'Google OAuth is not configured by the brokerage. Download a calendar '
            '(.ics) file instead; portal reminders continue to work.'
        )
    return True, ''


def google_write_available(user):
    return _google_ready(user)


def _event_payload(event):
    event_date = event['event_date']
    title = (event.get('title') or 'Reminder').strip()[:255]
    start_time = event.get('start_time')
    description = (event.get('description') or '').strip()
    location = (event.get('location') or '').strip()
    if start_time:
        tz = timezone.get_current_timezone()
        start_dt = timezone.make_aware(
            datetime.combine(event_date, start_time), tz,
        )
        end_dt = start_dt + timedelta(hours=1)
        start = {'dateTime': start_dt.isoformat()}
        end = {'dateTime': end_dt.isoformat()}
    else:
        start = {'date': event_date.isoformat()}
        end = {'date': (event_date + timedelta(days=1)).isoformat()}
    return {
        'summary': title,
        'description': description,
        'location': location,
        'start': start,
        'end': end,
    }


def _ics_escape(value):
    return (
        str(value or '').replace('\\', '\\\\').replace('\n', '\\n')
        .replace(',', '\\,').replace(';', '\\;')
    )


def build_ics(actions):
    """Build one VCALENDAR text for prepared CalendarAction rows."""
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//CB Elite//Brokerage Portal//EN',
        'CALSCALE:GREGORIAN',
    ]
    stamp = timezone.now().strftime('%Y%m%dT%H%M%SZ')
    for action in actions:
        uid = f'cbe-calendar-{action.pk}-{action.source_key}@cbelite'
        lines.extend([
            'BEGIN:VEVENT',
            f'UID:{_ics_escape(uid)[:240]}',
            f'DTSTAMP:{stamp}',
            f'SUMMARY:{_ics_escape(action.title)}',
        ])
        if action.start_time:
            start = datetime.combine(action.event_date, action.start_time)
            end = start + timedelta(hours=1)
            lines.append(f'DTSTART:{start.strftime("%Y%m%dT%H%M%S")}')
            lines.append(f'DTEND:{end.strftime("%Y%m%dT%H%M%S")}')
        else:
            start = action.event_date
            end = action.event_date + timedelta(days=1)
            lines.append(f'DTSTART;VALUE=DATE:{start.strftime("%Y%m%d")}')
            lines.append(f'DTEND;VALUE=DATE:{end.strftime("%Y%m%d")}')
        if action.description:
            lines.append(f'DESCRIPTION:{_ics_escape(action.description)}')
        if action.location:
            lines.append(f'LOCATION:{_ics_escape(action.location)}')
        lines.extend(['END:VEVENT'])
    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines) + '\r\n'


def prepare_calendar_actions(user, events, *, mode='ics', actor=None):
    """Create idempotent calendar actions from explicit confirmation.

    ``mode='ics'`` records prepared actions and returns them for download.
    ``mode='google'`` requires a connected write-scope grant and records the
    returned Google event id. Repeated submissions with the same source_key
    return the existing row and never create a duplicate.
    """
    if mode not in {'ics', 'google'}:
        raise CalendarActionError('Choose a valid calendar action.')
    if not events:
        raise CalendarActionError('Choose at least one date or event to add.')
    connection = None
    if mode == 'google':
        ready, reason = _google_ready(user)
        if not ready:
            raise CalendarActionError(reason)
        connection = getattr(user, 'calendar_connection', None)

    created_rows, skipped_rows, all_rows = [], [], []
    for event in events:
        source_key = (event.get('source_key') or '').strip()
        if not source_key:
            raise CalendarActionError('The calendar event is missing an identifier.')
        existing = CalendarAction.objects.filter(
            user=user, source_key=source_key,
        ).first()
        if existing is not None:
            # Already added to Google: never add twice. Already prepared for
            # download: keep one prepared item; an explicit later Google action
            # may upgrade it to added once, without creating another portal row.
            if existing.status == 'added' or (
                mode == 'ics' and existing.status == 'prepared'
            ):
                skipped_rows.append(existing)
                all_rows.append(existing)
                continue
        payload = _event_payload(event)
        google_event_id = ''
        if mode == 'google':
            try:
                result = google_services.create_google_calendar_event(connection, payload)
            except Exception as exc:
                # Never expose credentials/token text. Keep a safe error.
                raise CalendarActionError(
                    'Google Calendar could not create the event. Nothing was changed; '
                    'check the Google connection or download a calendar file instead.'
                ) from exc
            google_event_id = str(result.get('id') or '')
        try:
            with transaction.atomic():
                if existing is not None:
                    existing.title = payload['summary']
                    existing.event_date = event['event_date']
                    existing.start_time = event.get('start_time')
                    existing.description = payload['description']
                    existing.location = payload['location']
                    existing.status = 'added' if mode == 'google' else 'prepared'
                    if mode == 'google':
                        existing.google_event_id = google_event_id
                        existing.error = ''
                    existing.save()
                    row = existing
                    skipped = existing
                else:
                    row = CalendarAction.objects.create(
                        user=user,
                        source_type=event.get('source_type') or 'general',
                        source_key=source_key,
                        title=payload['summary'],
                        event_date=event['event_date'],
                        start_time=event.get('start_time'),
                        description=payload['description'],
                        location=payload['location'],
                        status='added' if mode == 'google' else 'prepared',
                        google_event_id=google_event_id,
                    )
                all_rows.append(row)
        except IntegrityError:
            existing = CalendarAction.objects.filter(
                user=user, source_key=source_key,
            ).first()
            skipped_rows.append(existing)
            if existing is not None:
                all_rows.append(existing)
            continue
        if mode == 'google':
            created_rows.append(row)
        else:
            created_rows.append(row)

    if created_rows:
        AuditLog.record(
            actor or user,
            'Calendar event action prepared' if mode == 'ics' else 'Google calendar event added',
            'CalendarAction', '',
            f'{len(created_rows)} explicit calendar action(s) recorded; no automatic invitations or emails were sent.',
        )
    return {
        'created': created_rows,
        'skipped': skipped_rows,
        'all': all_rows,
        'mode': mode,
    }
