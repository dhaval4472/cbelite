"""Google Contacts import and two-way Calendar sync with fake API services."""
from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from agents.models import AgentProfile
from contacts.models import Contact, FileContact
from core.models import AuditLog
from crm.models import CrmActivity
from integrations import services
from integrations.models import (
    CalendarConflict, CalendarConnection, CalendarEventLink,
)
from integrations.views import _calendar_connection_for
from tests.helpers import create_admin, create_agent, create_file


class FakeRequest:
    def __init__(self, value=None):
        self.value = value

    def execute(self):
        return self.value


class FakeEventsResource:
    def __init__(self, store):
        self.store = store
        self.calls = []
        self.counter = 0

    def insert(self, calendarId, body):
        self.counter += 1
        event_id = f'google-event-{self.counter}'
        event = {'id': event_id, 'etag': f'etag-{self.counter}', **body}
        self.store[event_id] = event
        self.calls.append(('insert', event))
        return FakeRequest(event)

    def update(self, calendarId, eventId, body):
        event = {'id': eventId, 'etag': f'etag-updated-{len(self.calls)}', **body}
        self.store[eventId] = event
        self.calls.append(('update', event))
        return FakeRequest(event)

    def delete(self, calendarId, eventId):
        self.store.pop(eventId, None)
        self.calls.append(('delete', eventId))
        return FakeRequest({})


class FakeCalendarService:
    def __init__(self):
        self.store = {}
        self.resource = FakeEventsResource(self.store)

    def events(self):
        return self.resource


def google_event(event_id='google-1', summary='Google meeting', **extra):
    event = {
        'id': event_id,
        'etag': 'etag-google-1',
        'status': 'confirmed',
        'summary': summary,
        'description': 'Google description',
        'location': 'Google place',
        'start': {'date': '2026-12-20'},
        'end': {'date': '2026-12-21'},
    }
    event.update(extra)
    return event


def google_person(email, given='Google', family='Person', **extra):
    person = {
        'resourceName': f'people/{email}',
        'names': [{'displayName': f'{given} {family}', 'givenName': given, 'familyName': family}],
        'emailAddresses': [{'value': email}],
        'phoneNumbers': [{'value': '204-555-0101'}],
        'organizations': [{'name': 'Google Co'}],
        'birthdays': [{'date': {'year': 1975, 'month': 4, 'day': 9}}],
        'addresses': [{
            'streetAddress': '10 Google Street', 'city': 'Winnipeg',
            'region': 'MB', 'postalCode': 'R3C 1A1', 'country': 'Canada',
        }],
    }
    person.update(extra)
    return person


class GoogleEncryptionTests(TestCase):
    def test_tokens_round_trip_and_are_not_stored_in_plaintext(self):
        user = create_agent('encrypt@cbelite.ca').user
        connection = CalendarConnection.objects.create(user=user)
        connection.set_refresh_token('refresh-secret-value')
        connection.set_access_token('access-secret-value', timezone.now())
        connection.save()
        connection.refresh_from_db()
        self.assertEqual(connection.get_refresh_token(), 'refresh-secret-value')
        self.assertEqual(connection.get_access_token(), 'access-secret-value')
        self.assertNotIn('refresh-secret-value', connection.encrypted_refresh_token)
        self.assertNotIn('access-secret-value', connection.encrypted_access_token)


class ContactSyncTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'sync.agent@cbelite.ca', first='', last='', cell_phone='',
            address='', city='', postal_code='',
        )
        self.connection = CalendarConnection.objects.create(user=self.agent.user)
        self.connection.set_refresh_token('refresh')
        self.connection.status = 'connected'
        self.connection.save()

    def test_import_creates_contacts_and_fills_blank_agent_profile(self):
        counts = services.sync_contacts(
            self.connection,
            people=[google_person('sync.agent@cbelite.ca')],
            next_sync_token='contact-token-1',
        )
        self.assertEqual(counts['people'], 1)
        self.assertEqual(counts['agent_profiles'], 1)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.first_name, 'Google')
        self.assertEqual(self.agent.last_name, 'Person')
        self.assertEqual(self.agent.dob, date(1975, 4, 9))
        self.assertEqual(self.agent.cell_phone, '204-555-0101')
        self.assertEqual(self.agent.google_resource_name, 'people/sync.agent@cbelite.ca')
        self.assertIsNotNone(self.agent.last_synced_at)
        # The login email is never changed by a contacts import.
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'sync.agent@cbelite.ca')
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.contacts_sync_token, 'contact-token-1')

        contact = Contact.objects.get(email='sync.agent@cbelite.ca')
        self.assertEqual(contact.city, 'Winnipeg')
        self.assertEqual(contact.dob, date(1975, 4, 9))
        self.assertTrue(contact.dob_year_known)

    def test_existing_manual_values_are_never_overwritten(self):
        contact = Contact.objects.create(
            first_name='Manual', last_name='Name', email='manual@example.ca',
            phone='204-555-9999', city='Manual City', dob=date(1980, 1, 2),
        )
        services.sync_contacts(
            self.connection,
            people=[google_person('manual@example.ca', given='Google', family='Replacement')],
            next_sync_token='token',
        )
        contact.refresh_from_db()
        self.assertEqual(contact.first_name, 'Manual')
        self.assertEqual(contact.last_name, 'Name')
        self.assertEqual(contact.phone, '204-555-9999')
        self.assertEqual(contact.city, 'Manual City')
        self.assertEqual(contact.dob, date(1980, 1, 2))
        self.assertEqual(contact.google_resource_name, 'people/manual@example.ca')
        self.assertIsNotNone(contact.last_synced_at)

    def test_birthday_without_a_year_keeps_the_month_and_day(self):
        person = google_person('noyear@example.ca')
        person['birthdays'] = [{'date': {'month': 4, 'day': 9}}]
        services.sync_contacts(self.connection, people=[person], next_sync_token='t')
        contact = Contact.objects.get(email='noyear@example.ca')
        self.assertEqual(contact.dob.month, 4)
        self.assertEqual(contact.dob.day, 9)
        self.assertFalse(contact.dob_year_known)
        self.assertEqual(contact.birthday_display, 'Apr 9')

    def test_people_without_email_are_skipped(self):
        counts = services.sync_contacts(
            self.connection,
            people=[{'names': [{'displayName': 'No Email'}]}],
            next_sync_token='t',
        )
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(Contact.objects.count(), 0)

    def test_google_imported_contact_is_private_to_the_importing_agent_in_crm(self):
        services.sync_contacts(
            self.connection,
            people=[google_person('imported.client@example.ca')],
            next_sync_token='t',
        )
        contact = Contact.objects.get(email='imported.client@example.ca')
        self.assertEqual(contact.imported_by, self.agent.user)
        self.client.force_login(self.agent.user)
        response = self.client.get('/crm/leads/add/')
        self.assertIn(contact, response.context['form'].fields['contact'].queryset)
        other = create_agent('other.importer@cbelite.ca')
        self.client.force_login(other.user)
        response = self.client.get('/crm/leads/add/')
        self.assertNotIn(contact, response.context['form'].fields['contact'].queryset)

    def test_workspace_directory_fills_only_blank_agent_fields(self):
        user = self.agent.user
        directory_user = {
            'primaryEmail': user.email,
            'name': {'fullName': 'Directory Name', 'givenName': 'Directory', 'familyName': 'Name'},
            'phones': [{'value': '204-555-0202'}],
            'locations': [{'streetAddress': '20 Directory Road', 'city': 'Winnipeg', 'postalCode': 'R3C 2B2'}],
            'id': 'directory-id',
        }
        counts = services.sync_workspace_directory(self.connection, users=[directory_user])
        self.assertEqual(counts['users'], 1)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.first_name, 'Directory')
        self.assertEqual(self.agent.last_name, 'Name')
        self.assertEqual(self.agent.cell_phone, '204-555-0202')
        self.assertEqual(self.agent.address, '20 Directory Road')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'sync.agent@cbelite.ca')


class CalendarSyncTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'calendar.agent@cbelite.ca', 'Cal', 'Agent',
            dob=date(1985, 4, 9),
            date_joined_cb=date(2018, 5, 10),
            msc_renewal_month=6,
            msc_renewal_day=11,
        )
        self.connection = CalendarConnection.objects.create(
            user=self.agent.user, calendar_id='primary',
            scopes='https://www.googleapis.com/auth/calendar.events',
            status='connected',
        )
        self.connection.set_refresh_token('refresh')
        self.connection.save()
        self.file = create_file(
            self.agent, '30 Calendar Crescent', representation='buyer',
            possession_date=date(2020, 7, 12), close_date=date(2020, 6, 1),
        )
        self.contact = Contact.objects.create(
            first_name='Birthday', last_name='Client', email='bday@example.ca',
            dob=date(1970, 8, 13),
        )
        link = FileContact(file=self.file, contact=self.contact, role='buyer')
        link.apply_snapshot()
        link.save()
        self.activity = CrmActivity.objects.create(
            agent=self.agent, kind='call', subject='Portal follow-up',
            due_date=date(2026, 12, 21),
        )

    def test_local_events_are_pushed_and_links_created(self):
        service = FakeCalendarService()
        counts = services.sync_calendar(
            self.connection, calendar_service=service, events=[], full_sync=True,
            today=date(2026, 12, 13),
        )
        self.assertGreater(counts['created'], 0)
        self.assertTrue(CalendarEventLink.objects.filter(
            connection=self.connection, local_kind='birthday',
        ).exists())
        self.assertTrue(CalendarEventLink.objects.filter(
            connection=self.connection, local_kind='home_anniversary',
        ).exists())
        self.assertTrue(CalendarEventLink.objects.filter(
            connection=self.connection, local_kind='crm_activity',
        ).exists())
        self.assertTrue(service.store)
        self.assertTrue(all(
            event.get('summary') for event in service.store.values()
        ))

    def test_google_event_is_imported_privately(self):
        service = FakeCalendarService()
        counts = services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=True, today=date(2026, 12, 13),
        )
        self.assertEqual(counts['imported'], 1)
        event = CalendarEventLink.objects.get(
            connection=self.connection, local_kind='google_event',
        )
        self.assertEqual(event.title, 'Google meeting')
        self.assertEqual(event.origin, 'google')
        other = create_agent('calendar.other@cbelite.ca')
        self.assertFalse(CalendarEventLink.objects.filter(
            user=other.user, title='Google meeting',
        ).exists())

    def test_google_edit_is_imported_when_the_portal_did_not_change(self):
        service = FakeCalendarService()
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=True, today=date(2026, 12, 13),
        )
        changed = google_event(summary='Google renamed this')
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[changed], full_sync=False, today=date(2026, 12, 13),
        )
        link = CalendarEventLink.objects.get(
            connection=self.connection, local_kind='google_event',
        )
        self.assertEqual(link.title, 'Google renamed this')

    def test_portal_edit_is_pushed_to_google(self):
        service = FakeCalendarService()
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=True, today=date(2026, 12, 13),
        )
        link = CalendarEventLink.objects.get(
            connection=self.connection, local_kind='google_event',
        )
        link.title = 'Portal renamed this'
        link.last_local_edit_at = timezone.now()
        link.save()
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=False, today=date(2026, 12, 13),
        )
        self.assertEqual(service.store['google-1']['summary'], 'Portal renamed this')
        link.refresh_from_db()
        self.assertEqual(link.origin, 'google')
        self.assertTrue(link.is_editable_in_portal)

    def test_both_sides_changed_records_a_conflict_and_portal_wins(self):
        service = FakeCalendarService()
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=True, today=date(2026, 12, 13),
        )
        link = CalendarEventLink.objects.get(
            connection=self.connection, local_kind='google_event',
        )
        link.title = 'Portal version'
        link.last_local_edit_at = timezone.now()
        link.save()
        counts = services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event(summary='Google version')], full_sync=False,
            today=date(2026, 12, 13),
        )
        self.assertEqual(counts['conflicts'], 1)
        self.assertEqual(service.store['google-1']['summary'], 'Portal version')
        conflict = CalendarConflict.objects.get(connection=self.connection)
        self.assertIsNone(conflict.reviewed_at)
        self.assertEqual(conflict.local_summary['title'], 'Portal version')
        self.assertEqual(conflict.google_summary['title'], 'Google version')

    def test_cancelled_google_event_is_not_silently_recreated(self):
        service = FakeCalendarService()
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event()], full_sync=True, today=date(2026, 12, 13),
        )
        link = CalendarEventLink.objects.get(
            connection=self.connection, local_kind='google_event',
        )
        services.sync_calendar(
            self.connection, calendar_service=service,
            events=[google_event(status='cancelled')], full_sync=False,
            today=date(2026, 12, 13),
        )
        link.refresh_from_db()
        self.assertEqual(link.status, 'cancelled')
        self.assertIsNotNone(link.google_deleted_at)
        # A later sync does not import or recreate it.
        before = CalendarEventLink.objects.filter(
            connection=self.connection, local_kind='google_event',
        ).count()
        services.sync_calendar(
            self.connection, calendar_service=service, events=[],
            full_sync=False, today=date(2026, 12, 13),
        )
        after = CalendarEventLink.objects.filter(
            connection=self.connection, local_kind='google_event',
        ).count()
        self.assertEqual(before, after)


class GoogleOAuthViewTests(TestCase):
    def setUp(self):
        self.agent = create_agent('oauth@cbelite.ca')
        self.client.force_login(self.agent.user)

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID='client-id',
        GOOGLE_OAUTH_CLIENT_SECRET='client-secret',
        GOOGLE_OAUTH_REDIRECT_URI='http://testserver/integrations/google/callback/',
    )
    def test_connect_and_callback_store_encrypted_tokens(self):
        class FakeFlow:
            def authorization_url(self, **kwargs):
                return 'https://accounts.google.com/o/oauth2/auth?state=fake-state', 'fake-state'

            def fetch_token(self, code):
                self.code = code

            credentials = type('Credentials', (), {
                'refresh_token': 'refresh-secret',
                'token': 'access-secret',
                'scopes': ['https://www.googleapis.com/auth/calendar.events'],
                'expiry': timezone.now() + timedelta(hours=1),
            })()

        with patch('integrations.views.google_api.build_flow', return_value=FakeFlow()), \
                patch('integrations.views.google_api.userinfo_email', return_value='google@example.com'):
            response = self.client.get('/integrations/google/connect/')
            self.assertEqual(response.status_code, 302)
            self.assertIn('accounts.google.com', response['Location'])
            response = self.client.get(
                '/integrations/google/callback/?state=fake-state&code=auth-code',
            )
            self.assertRedirects(response, '/integrations/google/')
        connection = CalendarConnection.objects.get(user=self.agent.user)
        self.assertEqual(connection.google_account_email, 'google@example.com')
        self.assertEqual(connection.get_refresh_token(), 'refresh-secret')
        self.assertNotIn('refresh-secret', connection.encrypted_refresh_token)
        self.assertTrue(AuditLog.objects.filter(action='Google account connected').exists())

    def test_admin_cannot_open_google_or_calendar_pages(self):
        admin = create_admin()
        self.client.force_login(admin)
        for url in ('/integrations/google/', '/integrations/calendar/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertRedirects(response, '/', fetch_redirect_response=False)

    def test_other_agent_cannot_edit_or_cancel_an_imported_event(self):
        service = FakeCalendarService()
        connection, _ = _calendar_connection_for(self.agent.user)
        connection.set_refresh_token('refresh')
        connection.status = 'connected'
        connection.save()
        services.sync_calendar(
            connection, calendar_service=service, events=[google_event()],
            full_sync=True, today=date(2026, 12, 13),
        )
        link = CalendarEventLink.objects.get(connection=connection, local_kind='google_event')
        other = create_agent('oauth.other@cbelite.ca')
        self.client.force_login(other.user)
        self.assertEqual(self.client.get(f'/integrations/calendar/{link.pk}/edit/').status_code, 404)
        self.assertEqual(
            self.client.post(f'/integrations/calendar/{link.pk}/cancel/').status_code, 404,
        )

    def test_portal_generated_event_is_read_only_in_the_calendar_page(self):
        self.agent.dob = date(1985, 4, 9)
        self.agent.save(update_fields=['dob'])
        connection, _ = _calendar_connection_for(self.agent.user)
        connection.set_refresh_token('refresh')
        connection.status = 'connected'
        connection.save()
        service = FakeCalendarService()
        services.sync_calendar(
            connection, calendar_service=service, events=[], full_sync=True,
            today=date(2026, 12, 13),
        )
        generated = CalendarEventLink.objects.filter(
            connection=connection,
        ).exclude(local_kind='google_event').first()
        self.assertIsNotNone(generated)
        self.assertEqual(
            self.client.get(f'/integrations/calendar/{generated.pk}/edit/').status_code, 404,
        )

    def test_conflict_review_marks_the_record_reviewed(self):
        connection, _ = _calendar_connection_for(self.agent.user)
        event = CalendarEventLink.objects.create(
            connection=connection, user=self.agent.user,
            local_kind='google_event', local_id='g1', origin='google',
            title='Event', start=timezone.now(), end=timezone.now() + timedelta(hours=1),
            google_event_id='g1',
        )
        conflict = CalendarConflict.objects.create(
            connection=connection, user=self.agent.user, event=event,
        )
        response = self.client.post(f'/integrations/google/conflicts/{conflict.pk}/review/')
        self.assertRedirects(response, '/integrations/google/')
        conflict.refresh_from_db()
        self.assertIsNotNone(conflict.reviewed_at)
        self.assertEqual(conflict.reviewed_by, self.agent.user)


class GoogleSyncCommandTests(TestCase):
    def setUp(self):
        self.agent = create_agent('command.sync@cbelite.ca')
        self.connection = CalendarConnection.objects.create(
            user=self.agent.user, status='connected',
            scopes='https://www.googleapis.com/auth/calendar.events',
        )
        self.connection.set_refresh_token('refresh')
        self.connection.save()

    def test_dry_run_lists_connections_without_calling_google(self):
        output = StringIO()
        call_command('sync_google_calendars', '--dry-run', stdout=output)
        self.assertIn('[dry-run]', output.getvalue())
        self.assertIn('command.sync@cbelite.ca', output.getvalue())

    def test_command_reports_sync_counts(self):
        with patch(
            'integrations.management.commands.sync_google_calendars.sync_connection',
            return_value={
                'contacts': {'created': 1, 'updated': 2, 'skipped': 0},
                'calendar': {
                    'imported': 1, 'created': 2, 'updated': 3,
                    'cancelled': 0, 'conflicts': 1,
                },
                'errors': [],
            },
        ):
            output = StringIO()
            call_command('sync_google_calendars', stdout=output)
        self.assertIn('contacts 1 new', output.getvalue())
        self.assertIn('calendar 1 imported', output.getvalue())
