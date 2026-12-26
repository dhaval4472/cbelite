from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.addresses import address_options, manitoba_addresses
from core.data.build_manitoba import civic_codes
from crm.models import CrmContact
from tests.helpers import create_admin, create_agent, create_file
from transactions.services import duplicate_address_matches


class AddressLookupTests(SimpleTestCase):
    def test_city_supplement_finds_new_roads_without_guessing_a_postal_code(self):
        expected = {
            'address': '89 Youngstown Road', 'city': 'Winnipeg', 'province': 'MB',
            'postal_code': 'R3Y 2L9', 'country': 'Canada',
        }
        for query in ('89 Young', '89 Youngstown', '89 Youngstown Rd.', '89 Youngstown Road, Winnipeg',
                      '89 Youngstown Road, Winnipeg, MB, Canada', '89 Youngstown Road, Winnipeg, MB R3Y 2L9, Canada'):
            with self.subTest(query=query):
                self.assertEqual(manitoba_addresses(query), [expected])
        self.assertIn(expected, manitoba_addresses('89 yo'))
        self.assertEqual(manitoba_addresses('88 Youngstown'), [])
        self.assertEqual(manitoba_addresses('90 Youngstown')[0]['postal_code'], '')
        self.assertEqual(manitoba_addresses('277 moonlight')[0]['postal_code'], 'R3Y 2N1')
        self.assertEqual(manitoba_addresses('277 moonlight')[0]['address'], '277 Moonlight Bay')

    def test_city_codes_ignore_blanks_conflicts_and_invalid_postal_codes(self):
        with TemporaryDirectory() as root:
            spring = Path(root, 'spring.csv')
            snow = Path(root, 'snow.csv')
            spring.write_text('Address,Postal Code\n1 MAIN ST,R3Y 2L9\n2 MAIN ST,R3Y 2L9\n3 MAIN ST,X9Y 9Z9\n')
            snow.write_text('address,postal_code\n1 Main St,\n2 MAIN ST,R2N 1S2\n4A MAIN ST,R3Y 2L9\n')
            codes = civic_codes([spring, snow])
        self.assertEqual(codes.get('1 MAIN ST'), 'R3Y2L9')
        self.assertFalse(codes.get('2 MAIN ST'))
        self.assertNotIn('3 MAIN ST', codes)
        self.assertNotIn('4 MAIN ST', codes)
        self.assertEqual(codes.get('4A MAIN ST'), 'R3Y2L9')

    def test_winnipeg_public_results_keep_permitted_saved_addresses(self):
        self.assertFalse(address_options('304 10th Street Brandon', [])['results'])
        saved = dict(manitoba_addresses('304 10th Street Brandon')[0])
        self.assertEqual(address_options('304 10th Street Brandon', [saved])['results'], [saved])
        incomplete = dict(manitoba_addresses('89 Young')[0], postal_code='')
        self.assertEqual(address_options('89 Young', [incomplete])['results'], manitoba_addresses('89 Young'))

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

    def test_lookup_is_local_even_for_unknown_addresses(self):
        for user in (self.admin, self.agent.user):
            self.client.force_login(user)
            row = self.client.get(self.url, {'q': '89 Young'}).json()['results'][0]
            self.assertEqual(row['postal_code'], 'R3Y 2L9')
            self.assertNotIn('lookup', row)
            self.assertEqual(self.client.get(self.url, {'q': '99999 Imaginary Road'}).json(), {'results': []})
            self.assertEqual(self.client.post('/address-suggestions/google/').status_code, 404)

    def test_autofill_keeps_the_duplicate_warning_for_abbreviated_saved_addresses(self):
        result = manitoba_addresses('111 Nutley')[0]
        matches = duplicate_address_matches(result['address'], result['city'], result['postal_code'])
        self.assertEqual(matches, [self.file])
        self.assertEqual(duplicate_address_matches('1-111 Nutley Circle'), [])
        self.assertEqual(duplicate_address_matches(result['address'], 'Brandon'), [])

    def test_city_address_uses_only_unambiguous_authorized_postal_codes(self):
        other = create_agent('second@example.test')
        create_file(other, '90 Youngstown Rd', postal_code='R0A 0A0')
        create_file(self.agent, '82 Youngstown Road', postal_code='R0B 0B0')
        self.client.force_login(self.agent.user)
        query = {'q': '90 Young'}
        response = self.client.get(self.url, query).json()
        self.assertIn('Open Government Licence – Winnipeg', response['attribution'])
        self.assertEqual(response['results'], manitoba_addresses('90 Young'))
        create_file(self.agent, '90 Youngstown Road', postal_code='R0C0C0')
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual([r['postal_code'] for r in rows], ['R0C 0C0'])
        self.client.force_login(self.admin)
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual(rows[0]['postal_code'], '')
        self.assertEqual(manitoba_addresses('90 Young')[0]['postal_code'], '')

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
                    self.assertNotContains(page, 'data-map-fallback')
                    self.assertNotContains(page, 'Check Google Maps')
