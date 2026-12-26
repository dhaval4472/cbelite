import json
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.addresses import manitoba_addresses
from crm.models import CrmContact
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

    def predictions(self, connection, ticket):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({'suggestions': [{'placePrediction': {
            'placeId': 'fixture_place', 'text': {'text': '89 Youngstown Road, Winnipeg, MB'},
        }}]})
        page = self.client.post(self.url, {'ticket': ticket})
        self.assertIn('no-store', page['Cache-Control'])
        self.assertNotContains(page, 'test-fixture-only')
        method, path = connection.return_value.request.call_args.args
        self.assertEqual((method, path), ('POST', '/v1/places:autocomplete'))
        payload = json.loads(connection.return_value.request.call_args.kwargs['body'])
        self.assertEqual(payload['includedRegionCodes'], ['ca'])
        return page.json()['results'][0]['ticket'], payload

    def test_details_only_after_selection_and_never_fill_another_house(self, connection):
        local = self.local('89 Young')['results'][0]
        connection.assert_not_called()
        ticket, payload = self.predictions(connection, local['lookup'])
        self.assertEqual(payload['input'], '89 Youngstown Road, Winnipeg, MB, Canada')
        self.assertEqual(connection.return_value.request.call_count, 1)
        response = connection.return_value.getresponse.return_value
        for number, accepted in [('90', False), ('89', True)]:
            response.read.return_value = json.dumps({'addressComponents': [
                {'types': ['street_number'], 'longText': number},
                {'types': ['route'], 'longText': 'Youngstown Rd'},
                {'types': ['locality'], 'longText': 'Winnipeg'},
                {'types': ['administrative_area_level_1'], 'shortText': 'MB'},
                {'types': ['country'], 'shortText': 'CA'},
                {'types': ['postal_code'], 'longText': 'R0A0A0'},
            ]})
            result = self.client.post(self.url, {'ticket': ticket}).json()
            if accepted:
                self.assertEqual(result['result']['postal_code'], 'R0A 0A0')
            else:
                self.assertEqual(result, {})
        method, path = connection.return_value.request.call_args.args
        self.assertEqual(method, 'GET')
        self.assertIn('/v1/places/fixture_place?', path)
        self.assertIn(payload['sessionToken'], path)
        self.assertNotIn('test-fixture-only', path)
        self.assertEqual(self.local('89 Young')['results'][0]['postal_code'], '')

    def test_miss_and_quota_or_connection_failure(self, connection):
        ticket = self.local('99999 Imaginary Road')['lookup']
        _, payload = self.predictions(connection, ticket)
        self.assertEqual(payload['input'], '99999 Imaginary Road')
        connection.return_value.getresponse.return_value.status = 429
        self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
        connection.return_value.getresponse.side_effect = TimeoutError
        self.assertEqual(self.client.post(self.url, {'ticket': ticket}).json(), {})
