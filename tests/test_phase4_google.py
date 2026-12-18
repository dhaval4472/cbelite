"""Read-only Google Calendar display and reviewed Google Contacts import."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from contacts.models import Contact
from core.models import AuditLog
from crm.models import CrmContact, CrmImportBatch, CrmImportRow
from integrations import google_api, services
from integrations.models import CalendarConnection
from tests.helpers import create_admin, create_agent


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


class GoogleConnectionTests(TestCase):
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

    def test_oauth_scopes_keep_contacts_read_only_and_limit_calendar_write(self):
        self.assertIn('https://www.googleapis.com/auth/calendar.readonly', google_api.SCOPES)
        self.assertIn('https://www.googleapis.com/auth/contacts.readonly', google_api.SCOPES)
        # Least-privilege event scope is requested for explicit user-confirmed
        # calendar actions; existing read-only connections must reconnect.
        self.assertIn('https://www.googleapis.com/auth/calendar.events', google_api.SCOPES)
        self.assertNotIn('https://www.googleapis.com/auth/calendar', google_api.SCOPES)

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID='client-id',
        GOOGLE_OAUTH_CLIENT_SECRET='client-secret',
        GOOGLE_OAUTH_REDIRECT_URI='http://testserver/integrations/google/callback/',
    )
    def test_connect_and_callback_store_encrypted_tokens(self):
        agent = create_agent('oauth@cbelite.ca')
        self.client.force_login(agent.user)

        class FakeFlow:
            def __init__(self, code_verifier=None):
                self.code_verifier = code_verifier
                self.fetched_code = None
                self.fetched_verifier = None
                self.credentials = type('Credentials', (), {
                    'refresh_token': 'refresh-secret',
                    'token': 'access-secret',
                    'scopes': [
                        'https://www.googleapis.com/auth/calendar.readonly',
                        'https://www.googleapis.com/auth/contacts.readonly',
                    ],
                    'expiry': timezone.now() + timedelta(hours=1),
                })()

            def authorization_url(self, **kwargs):
                if not self.code_verifier:
                    self.code_verifier = (
                        'fake-pkce-verifier-1234567890123456789012345678901234567890'
                    )
                return (
                    'https://accounts.google.com/o/oauth2/auth?state=fake-state'
                    f'&code_challenge={self.code_verifier}',
                    'fake-state',
                )

            def fetch_token(self, code):
                self.fetched_code = code
                self.fetched_verifier = self.code_verifier

        connected_flows = []

        def fake_build_flow(redirect_uri, state=None, code_verifier=None):
            flow = FakeFlow(code_verifier=code_verifier)
            connected_flows.append((redirect_uri, state, code_verifier, flow))
            return flow

        with patch(
            'integrations.views.google_api.build_flow',
            side_effect=fake_build_flow,
        ), patch(
            'integrations.views.google_api.userinfo_email',
            return_value='google@example.com',
        ):
            response = self.client.get('/integrations/google/connect/')
            self.assertEqual(response.status_code, 302)
            self.assertIn('accounts.google.com', response['Location'])
            verifier = self.client.session['google_oauth_code_verifier']
            self.assertTrue(verifier)
            response = self.client.get(
                '/integrations/google/callback/?state=fake-state&code=auth-code',
            )
            self.assertRedirects(response, '/integrations/google/')
        self.assertEqual(len(connected_flows), 2)
        callback_redirect, callback_state, callback_verifier, callback_flow = (
            connected_flows[1]
        )
        self.assertEqual(callback_state, 'fake-state')
        self.assertEqual(callback_verifier, verifier)
        self.assertEqual(callback_flow.fetched_code, 'auth-code')
        self.assertEqual(callback_flow.fetched_verifier, verifier)
        self.assertNotIn('google_oauth_state', self.client.session)
        self.assertNotIn('google_oauth_redirect_uri', self.client.session)
        self.assertNotIn('google_oauth_code_verifier', self.client.session)
        connection = CalendarConnection.objects.get(user=agent.user)
        self.assertEqual(connection.google_account_email, 'google@example.com')
        self.assertEqual(connection.get_refresh_token(), 'refresh-secret')
        self.assertNotIn('refresh-secret', connection.encrypted_refresh_token)
        self.assertTrue(connection.has_calendar_scope)
        self.assertTrue(connection.has_contacts_scope)
        self.assertTrue(AuditLog.objects.filter(action='Google account connected').exists())

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID='client-id.apps.googleusercontent.com',
        GOOGLE_OAUTH_CLIENT_SECRET='client-secret',
        GOOGLE_OAUTH_REDIRECT_URI='http://testserver/integrations/google/callback/',
    )
    def test_pkce_code_verifier_round_trips_between_connect_and_callback_flows(self):
        flow = google_api.build_flow(
            'http://testserver/integrations/google/callback/',
        )
        auth_url, state = flow.authorization_url(
            access_type='offline',
            include_granted_scopes='true',
            prompt='consent',
        )
        self.assertTrue(flow.code_verifier)
        self.assertIn('code_challenge=', auth_url)
        rebuilt = google_api.build_flow(
            'http://testserver/integrations/google/callback/',
            state=state,
            code_verifier=flow.code_verifier,
        )
        self.assertEqual(rebuilt.code_verifier, flow.code_verifier)

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID='client-id',
        GOOGLE_OAUTH_CLIENT_SECRET='client-secret',
        GOOGLE_OAUTH_REDIRECT_URI='http://testserver/integrations/google/callback/',
    )
    def test_callback_failure_logs_safe_reason_and_clears_oauth_session(self):
        agent = create_agent('oauth.fail@cbelite.ca')
        self.client.force_login(agent.user)
        session = self.client.session
        session['google_oauth_state'] = 'expected-state'
        session['google_oauth_redirect_uri'] = (
            'http://testserver/integrations/google/callback/'
        )
        session['google_oauth_code_verifier'] = 'secret-verifier-value'
        session.save()

        class FailingFlow:
            code_verifier = 'secret-verifier-value'

            def fetch_token(self, code):
                raise RuntimeError(f'token exchange failed for {code}')

        with patch(
            'integrations.views.google_api.build_flow',
            return_value=FailingFlow(),
        ), self.assertLogs('integrations.views', level='WARNING') as logs:
            response = self.client.get(
                '/integrations/google/callback/?state=expected-state&code=secret-code',
                follow=True,
            )
        self.assertRedirects(
            response, '/integrations/google/',
            fetch_redirect_response=False,
        )
        self.assertContains(response, 'Google could not be connected')
        logged = '\n'.join(logs.output)
        self.assertIn('RuntimeError', logged)
        self.assertNotIn('secret-code', logged)
        self.assertNotIn('secret-verifier-value', logged)
        self.assertNotIn('google_oauth_state', self.client.session)
        self.assertNotIn('google_oauth_redirect_uri', self.client.session)
        self.assertNotIn('google_oauth_code_verifier', self.client.session)

    def test_admin_cannot_open_google_or_calendar_pages(self):
        admin = create_admin()
        self.client.force_login(admin)
        for url in ('/integrations/google/', '/integrations/calendar/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertRedirects(response, '/', fetch_redirect_response=False)


class CalendarDisplayTests(TestCase):
    def setUp(self):
        self.agent = create_agent('calendar.view@cbelite.ca')
        self.client.force_login(self.agent.user)

    def test_not_connected_page_offers_connect_and_portal_still_works(self):
        page = self.client.get('/integrations/calendar/')
        self.assertContains(page, 'Connect Google to see your calendar here')
        self.assertContains(page, 'never creates events automatically')
        self.assertEqual(self.client.get('/my-home/').status_code, 200)

    def test_connected_calendar_is_displayed_read_only(self):
        connection = CalendarConnection.objects.create(
            user=self.agent.user,
            scopes='https://www.googleapis.com/auth/calendar.readonly',
            status='connected',
        )
        connection.set_refresh_token('refresh')
        connection.save()
        start = timezone.now() + timedelta(days=1)
        events = [{
            'title': 'Private Google Meeting',
            'description': 'Google description',
            'location': 'Google place',
            'start': start,
            'end': start + timedelta(hours=1),
            'all_day': False,
            'status': 'confirmed',
            'html_link': 'https://calendar.google.com/event',
        }]
        with patch(
            'integrations.views.services.fetch_calendar_events_for_display',
            return_value=events,
        ) as fetch:
            page = self.client.get('/integrations/calendar/')
        fetch.assert_called_once()
        self.assertContains(page, 'Private Google Meeting')
        self.assertContains(page, 'Google place')
        self.assertNotContains(page, 'Cancel event')
        self.assertNotContains(page, 'Sync now')
        self.assertNotContains(page, 'calendar/' + str(1) + '/edit/')

    def test_calendar_failure_is_graceful_and_never_creates_local_events(self):
        connection = CalendarConnection.objects.create(
            user=self.agent.user,
            scopes='https://www.googleapis.com/auth/calendar.readonly',
            status='connected',
        )
        connection.set_refresh_token('refresh')
        connection.save()
        with patch(
            'integrations.views.services.fetch_calendar_events_for_display',
            side_effect=RuntimeError('expired token secret-value'),
        ):
            page = self.client.get('/integrations/calendar/')
        self.assertContains(page, 'Calendar could not be loaded')
        self.assertNotContains(page, 'secret-value')
        connection.refresh_from_db()
        self.assertEqual(connection.status, 'error')
        self.assertNotIn('secret-value', connection.last_error)


class GoogleContactsImportTests(TestCase):
    def setUp(self):
        self.agent = create_agent('import.agent@cbelite.ca')
        self.other = create_agent('import.other@cbelite.ca')
        self.admin = create_admin()
        self.connection = CalendarConnection.objects.create(
            user=self.agent.user, status='connected',
            scopes='https://www.googleapis.com/auth/contacts.readonly',
        )
        self.connection.set_refresh_token('refresh')
        self.connection.save()

    def test_import_review_creates_new_and_fills_blank_fields_only(self):
        existing = CrmContact.objects.create(
            agent=self.agent, name='Manual Name', email='existing@example.ca',
            notes='Manual private note', classification='customer',
        )
        people = [
            google_person('new.client@example.ca', given='New', family='Client'),
            google_person('existing@example.ca', given='Google', family='Overwrite'),
        ]
        batch = services.create_import_batch(self.connection, people, actor=self.agent.user)
        self.assertEqual(batch.rows.count(), 2)
        duplicate_row = batch.rows.get(duplicate_of=existing)
        self.assertIn('same email', duplicate_row.match_reason)
        self.assertEqual(duplicate_row.action, 'skip')
        new_row = batch.rows.exclude(duplicate_of=existing).get()

        blocked = self.client.get(f'/crm/contacts/import/google/{batch.pk}/')
        # Login is required for the review page.
        self.assertEqual(blocked.status_code, 302)

        self.client.force_login(self.agent.user)
        page = self.client.get(f'/crm/contacts/import/google/{batch.pk}/')
        self.assertContains(page, 'Review Google Contacts import')
        self.assertContains(page, 'Manual Name')
        response = self.client.post(f'/crm/contacts/import/google/{batch.pk}/', {
            f'action_{new_row.pk}': 'import_new',
            f'action_{duplicate_row.pk}': 'merge_blank',
        })
        self.assertRedirects(response, '/crm/contacts/')
        created = CrmContact.objects.get(agent=self.agent, email='new.client@example.ca')
        self.assertEqual(created.name, 'New Client')
        self.assertEqual(created.phone, '204-555-0101')
        self.assertEqual(created.classification, 'lead')
        existing.refresh_from_db()
        self.assertEqual(existing.name, 'Manual Name')
        self.assertEqual(existing.notes, 'Manual private note')
        self.assertEqual(existing.classification, 'customer')
        self.assertEqual(existing.phone, '204-555-0101')
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'completed')
        self.assertEqual(Contact.objects.count(), 0)
        audit = AuditLog.objects.filter(action='Google Contacts import completed').latest('pk')
        self.assertNotIn('new.client@example.ca', audit.summary)
        self.assertNotIn('Manual private note', audit.summary)

    def test_other_agent_and_admin_cannot_review_import_batch(self):
        batch = services.create_import_batch(
            self.connection, [google_person('private@example.ca')],
            actor=self.agent.user,
        )
        self.client.force_login(self.other.user)
        self.assertEqual(
            self.client.get(f'/crm/contacts/import/google/{batch.pk}/').status_code, 404,
        )
        self.client.force_login(self.admin)
        self.assertRedirects(
            self.client.get(f'/crm/contacts/import/google/{batch.pk}/'), '/',
            fetch_redirect_response=False,
        )

    def test_google_import_requires_connection_and_start_is_audited(self):
        self.client.force_login(self.agent.user)
        with patch(
            'integrations.services.fetch_google_people',
            return_value=[google_person('fetched@example.ca')],
        ):
            response = self.client.post('/crm/contacts/import/google/')
        self.assertEqual(response.status_code, 302)
        batch = CrmImportBatch.objects.get(agent=self.agent)
        self.assertRedirects(response, f'/crm/contacts/import/google/{batch.pk}/')
        self.assertTrue(AuditLog.objects.filter(action='Google Contacts import staged').exists())

    def test_google_import_does_not_overwrite_or_create_shared_contacts(self):
        self.client.force_login(self.agent.user)
        with patch(
            'integrations.services.fetch_google_people',
            return_value=[google_person('manual@example.ca')],
        ):
            self.client.post('/crm/contacts/import/google/')
        batch = CrmImportBatch.objects.get(agent=self.agent)
        self.client.post(f'/crm/contacts/import/google/{batch.pk}/', {
            f'action_{batch.rows.get().pk}': 'import_new',
        })
        self.assertTrue(CrmContact.objects.filter(agent=self.agent, email='manual@example.ca').exists())
        self.assertFalse(Contact.objects.filter(email='manual@example.ca').exists())
