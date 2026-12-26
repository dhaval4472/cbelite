import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from django.db import DatabaseError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.addresses import manitoba_addresses
from crm.models import CrmContact
from integrations.models import PlacesUsage
from tests.helpers import create_admin, create_agent, create_file
from transactions.services import duplicate_address_matches


class AddressLookupTests(SimpleTestCase):
    def test_city_supplement_finds_new_roads_without_guessing_a_postal_code(self):
        expected = {
            'address': '89 Youngstown Road', 'city': 'Winnipeg', 'province': 'MB',
            'postal_code': '', 'country': 'Canada',
        }
        for query in ('89 Young', '89 Youngstown', '89 Youngstown Rd.', '89 Youngstown Road, Winnipeg'):
            with self.subTest(query=query):
                self.assertEqual(manitoba_addresses(query), [expected])
        self.assertIn(expected, manitoba_addresses('89 yo'))
        self.assertEqual(manitoba_addresses('88 Youngstown'), [])
        self.assertEqual(manitoba_addresses('277 moonlight')[0]['address'], '277 Moonlight Bay')

    def test_partial_street_full_name_city_and_postal_code(self):
        expected = {
            'address': '111 Nutley Circle', 'city': 'Winnipeg', 'province': 'MB',
            'postal_code': 'R2N 1S2', 'country': 'Canada',
        }
        for query in ('111 nuT', '111 Nutley Cir.', '111 Nutley Circle', '111 Nutley Winnipeg',
                      '111 Nutley Cir, Winnipeg'):
            with self.subTest(query=query):
                self.assertIn(expected, manitoba_addresses(query))
        rows = manitoba_addresses('r2n 1s2')
        self.assertTrue(rows)
        self.assertTrue(all(row['postal_code'] == 'R2N 1S2' for row in rows))

    def test_units_abbreviations_and_other_municipalities(self):
        self.assertEqual(manitoba_addresses('#102-123 Main St')[0]['address'], '102-123 Main Street')
        self.assertEqual(manitoba_addresses('111 st annes rd')[0]['address'], "111 St. Anne's Road")
        self.assertEqual(manitoba_addresses('304 10th Street Brandon')[0]['postal_code'], 'R7A 4G1')
        self.assertEqual(manitoba_addresses('99999999 Nutley'), [])
        self.assertLessEqual(len(manitoba_addresses('123 ma')), 10)


@override_settings(GOOGLE_MAPS_DEMO_KEY='')
class AddressSuggestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_admin()
        cls.agent = create_agent('agent@example.test')
        cls.file = create_file(cls.agent, '111 Nutley Cir', postal_code='R2N1S2')
        cls.url = reverse('address_suggestions')

    def test_roles_see_complete_address_once_and_no_private_contact_leak(self):
        other = create_agent('other@example.test')
        CrmContact.objects.create(agent=other, name='Private', address='111 Nutley Private')
        self.assertEqual(self.client.get(self.url, {'q': '111 Nut'}).status_code, 403)
        for user in (self.admin, self.agent.user):
            self.client.force_login(user)
            response = self.client.get(self.url, {'q': '111   Nut'})
            self.assertIn('no-store', response['Cache-Control'])
            self.assertIn('Statistics Canada', response.json()['attribution'])
            self.assertEqual(response.json()['results'], manitoba_addresses('111 Nut'))
            self.assertEqual(self.client.get(self.url, {'q': 'Nu'}).json()['results'], [])
            self.assertEqual(self.client.get(self.url, {'q': 'x' * 301}).json()['results'], [])

    def test_autofill_keeps_the_duplicate_warning_for_abbreviated_saved_addresses(self):
        result = manitoba_addresses('111 Nutley')[0]
        matches = duplicate_address_matches(result['address'], result['city'], result['postal_code'])
        self.assertEqual(matches, [self.file])
        self.assertEqual(duplicate_address_matches('1-111 Nutley Circle'), [])
        self.assertEqual(duplicate_address_matches(result['address'], 'Brandon'), [])

    def test_city_address_uses_only_unambiguous_authorized_postal_codes(self):
        other = create_agent('second@example.test')
        create_file(other, '89 Youngstown Rd', postal_code='R0A 0A0')
        create_file(self.agent, '90 Youngstown Road', postal_code='R0B 0B0')
        self.client.force_login(self.agent.user)
        query = {'q': '89 Young'}
        response = self.client.get(self.url, query).json()
        self.assertIn('Open Government Licence – Winnipeg', response['attribution'])
        self.assertEqual(response['results'], manitoba_addresses('89 Young'))
        create_file(self.agent, '89 Youngstown Road', postal_code='R0C0C0')
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual([r['postal_code'] for r in rows], ['R0C 0C0'])
        self.client.force_login(self.admin)
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual(rows[0]['postal_code'], '')
        self.assertEqual(manitoba_addresses('89 Young')[0]['postal_code'], '')

    @override_settings(PORTAL_SHOW_COMPANY_SETTINGS=True)
    def test_address_entry_forms_have_suggestion_controls(self):
        for user, urls in (
            (self.admin, ['/files/add/', '/agents/add/', '/company/offices/',
                          f'/files/{self.file.pk}/contacts/add/']),
            (self.agent.user, ['/my-files/add/', '/crm/contacts/add/', '/crm/open-houses/',
                               '/crm/open-houses/add/', f'/files/{self.file.pk}/contacts/add/']),
        ):
            self.client.force_login(user)
            for url in urls:
                with self.subTest(role=user.role, url=url):
                    page = self.client.get(url)
                    self.assertContains(page, 'data-address-suggest')
                    self.assertContains(page, 'data-suggest-url="/address-suggestions/"')
                    self.assertContains(page, 'data-typeahead-menu')
                    self.assertContains(page, 'data-map-link')


@override_settings(GOOGLE_MAPS_DEMO_KEY='test-fixture-only')
@patch('integrations.address_lookup.HTTPSConnection')
class GoogleAddressFallbackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_admin()
        cls.agent = create_agent('demo@example.test')
        cls.url = reverse('google_address_lookup')

    def setUp(self):
        self.client.force_login(self.agent.user)

    def local(self, query):
        return self.client.get(reverse('address_suggestions'), {'q': query}).json()

    @override_settings(GOOGLE_MAPS_DEMO_KEY='')
    def test_keyless_search_never_calls_google(self, connection):
        self.assertNotIn('lookup', self.local('99999 Imaginary Road'))
        self.assertNotIn('lookup', self.local('89 Young')['results'][0])
        self.assertEqual(self.client.post(self.url, {'ticket': 'invalid'}).json(), {})
        connection.assert_not_called()
        self.assertFalse(PlacesUsage.objects.exists())

    def test_complete_local_addresses_and_short_inputs_never_offer_api(self, connection):
        self.assertNotIn('lookup', self.local('111 Nutley')['results'][0])
        self.assertNotIn('lookup', self.local('9999'))
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client().post(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {'ticket': 'invalid'}).json(), {})
        connection.assert_not_called()

    def test_ticket_requires_csrf_and_same_user(self, connection):
        ticket = self.local('99999 Imaginary Road')['lookup']
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.agent.user)
        self.assertEqual(client.post(self.url, {'ticket': ticket}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        connection.assert_not_called()

    @staticmethod
    def places(*place_ids):
        return json.dumps({'suggestions': [{'placePrediction': {
            'placeId': place_id, 'text': {'text': '89 Youngstown Road, Winnipeg, MB'},
        }} for place_id in place_ids]})

    @staticmethod
    def details(**changes):
        values = dict(street_number='89', route='Youngstown Rd', locality='Winnipeg',
                      administrative_area_level_1='MB', country='CA', postal_code='R0A0A0')
        values.update(changes)
        return json.dumps({'addressComponents': [
            {'types': [kind], 'longText': value, 'shortText': value}
            for kind, value in values.items() if value
        ]})

    def predictions(self, connection, ticket):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = self.places('fixture_place')
        page = self.client.post(self.url, {'ticket': ticket})
        self.assertIn('no-store', page['Cache-Control'])
        self.assertNotContains(page, 'test-fixture-only')
        method, path = connection.return_value.request.call_args.args
        self.assertEqual((method, path), ('POST', '/v1/places:autocomplete'))
        payload = json.loads(connection.return_value.request.call_args.kwargs['body'])
        self.assertEqual(payload['includedRegionCodes'], ['ca'])
        return page.json()['results'][0]['ticket'], payload

    def test_single_local_selection_completes_postal_code_only(self, connection):
        local = self.local('89 Young')['results'][0]
        connection.assert_not_called()
        self.assertFalse(PlacesUsage.objects.exists())
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.side_effect = [self.places('fixture_place'), self.details()]
        page = self.client.post(self.url, {'ticket': local['lookup']})
        self.assertEqual(page.json(), {'postal_code': 'R0A 0A0'})
        self.assertIn('no-store', page['Cache-Control'])
        self.assertEqual(connection.return_value.request.call_count, 2)
        usage = PlacesUsage.objects.get()
        self.assertEqual((usage.autocomplete, usage.details), (1, 1))
        first = connection.return_value.request.call_args_list[0]
        payload = json.loads(first.kwargs['body'])
        self.assertEqual(payload['input'], '89 Youngstown Road, Winnipeg, MB, Canada')
        method, path = connection.return_value.request.call_args.args
        self.assertEqual(method, 'GET')
        self.assertIn('/v1/places/fixture_place?', path)
        self.assertIn(payload['sessionToken'], path)
        self.assertNotIn('test-fixture-only', path)
        self.assertEqual(self.local('89 Young')['results'][0]['postal_code'], '')

    def test_ambiguous_or_missing_suggestions_do_not_request_details(self, connection):
        ticket = self.local('89 Young')['results'][0]['lookup']
        response = connection.return_value.getresponse.return_value
        response.status = 200
        for places in [self.places(), self.places('one', 'two')]:
            response.read.return_value = places
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        self.assertEqual(connection.return_value.request.call_count, 2)

    def test_never_copy_mismatched_or_incomplete_postal_codes(self, connection):
        ticket = self.local('89 Young')['results'][0]['lookup']
        response = connection.return_value.getresponse.return_value
        response.status = 200
        for change in [
            {'street_number': '90'}, {'route': 'Youngstown Avenue'}, {'subpremise': '2'},
            {'locality': 'Brandon'}, {'administrative_area_level_1': 'ON'}, {'country': 'US'},
            {'postal_code': ''}, {'postal_code': 'R0A'}, {'postal_code': 'M5V 3A8'},
        ]:
            with self.subTest(change=change):
                response.read.side_effect = [self.places('fixture_place'), self.details(**change)]
                self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})

    def test_unmatched_search_still_needs_user_to_choose_google_address(self, connection):
        ticket = self.local('99999 Imaginary Road')['lookup']
        selection, _ = self.predictions(connection, ticket)
        self.assertEqual(connection.return_value.request.call_count, 1)
        connection.return_value.getresponse.return_value.read.return_value = self.details()
        row = self.client.post(self.url, {'ticket': selection}).json()['result']
        self.assertEqual(row['address'], '89 Youngstown Rd')
        self.assertEqual(row['postal_code'], 'R0A 0A0')

    def test_miss_and_timeout_count_each_attempt(self, connection):
        ticket = self.local('99999 Imaginary Road')['lookup']
        _, payload = self.predictions(connection, ticket)
        self.assertEqual(payload['input'], '99999 Imaginary Road')
        connection.return_value.getresponse.side_effect = TimeoutError
        self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        self.assertEqual(PlacesUsage.objects.get().autocomplete, 2)

    def test_daily_cutoff_is_shared_and_resets_at_pacific_midnight(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.side_effect = [self.places('fixture_place'), self.details()]
        with patch('integrations.address_lookup.timezone.now') as clock:
            clock.return_value = datetime(2026, 7, 14, 6, 59, tzinfo=timezone.utc)
            usage = PlacesUsage.objects.create(day=date(2026, 7, 13), autocomplete=45, details=43)
            ticket = self.local('89 Young')['results'][0]['lookup']
            self.assertIn('postal_code', self.client.post(self.url, {'ticket': ticket}).json())
            usage.refresh_from_db()
            self.assertEqual((usage.autocomplete, usage.details), (46, 44))
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
            self.client.force_login(self.admin)
            self.assertNotIn('lookup', self.local('89 Young')['results'][0])
            self.assertNotIn('lookup', self.local('99999 Imaginary Road'))
            self.assertEqual(self.local('111 Nutley')['results'][0]['postal_code'], 'R2N 1S2')
            self.assertEqual(connection.return_value.request.call_count, 2)
            clock.return_value += timedelta(minutes=1)
            ticket = self.local('99999 Imaginary Road')['lookup']
            response.read.side_effect = None
            self.predictions(connection, ticket)
            self.assertEqual(PlacesUsage.objects.get(day=date(2026, 7, 14)).autocomplete, 1)

    def test_last_space_is_for_details_and_old_tickets_cannot_exceed_limit(self, connection):
        ticket = self.local('99999 Imaginary Road')['lookup']
        selection, _ = self.predictions(connection, ticket)
        PlacesUsage.objects.update(autocomplete=89)
        self.assertNotIn('lookup', self.local('99999 Imaginary Road'))
        self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        connection.return_value.getresponse.return_value.read.return_value = self.details()
        self.assertIn('result', self.client.post(self.url, {'ticket': selection}).json())
        self.assertEqual(self.client.post(self.url, {'ticket': selection}).json(), {})
        self.assertEqual(connection.return_value.request.call_count, 2)
        self.assertEqual(PlacesUsage.objects.get().details, 1)

    def test_monthly_limits_are_separate_and_reset_in_pacific_time(self, connection):
        with patch('integrations.address_lookup.timezone.now') as clock:
            clock.return_value = datetime(2027, 1, 1, 7, 59, tzinfo=timezone.utc)
            previous = PlacesUsage.objects.create(day=date(2026, 12, 2), autocomplete=8999, details=8999)
            PlacesUsage.objects.create(day=date(2026, 12, 30), autocomplete=1)
            self.assertNotIn('lookup', self.local('99999 Imaginary Road'))
            previous.autocomplete = 0
            previous.details = 9000
            previous.save()
            self.assertNotIn('lookup', self.local('89 Young')['results'][0])
            clock.return_value += timedelta(minutes=1)
            self.assertIn('lookup', self.local('89 Young')['results'][0])
        connection.assert_not_called()

    def test_provider_quota_response_stops_requests_until_retry(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 429
        response.getheader.return_value = '60'
        with patch('integrations.address_lookup.timezone.now') as clock:
            clock.return_value = datetime(2026, 12, 20, 14, tzinfo=timezone.utc)
            ticket = self.local('99999 Imaginary Road')['lookup']
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
            self.assertNotIn('lookup', self.local('89 Young')['results'][0])
            clock.return_value += timedelta(seconds=60)
            response.getheader.return_value = None
            self.assertIn('lookup', self.local('89 Young')['results'][0])
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
            self.assertEqual(PlacesUsage.objects.get().paused_until,
                             datetime(2026, 12, 21, 8, tzinfo=timezone.utc))
        self.assertEqual(connection.return_value.request.call_count, 2)

    def test_counter_failure_keeps_local_search_without_calling_google(self, connection):
        ticket = self.local('89 Young')['results'][0]['lookup']
        with patch('integrations.address_lookup._has_room', side_effect=DatabaseError):
            self.assertNotIn('lookup', self.local('89 Young')['results'][0])
            self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        connection.assert_not_called()
