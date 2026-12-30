import gzip
import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.addresses import _streets, address_options, manitoba_addresses
from core.data import build_possible_codes
from core.data.build_manitoba import add_winnipeg, civic_codes
from core.data.build_possible_codes import street_suggestions
from core.models import AuditLog, ConfirmedPostalCode
from crm.models import CrmContact
from tests.helpers import create_admin, create_agent, create_file
from transactions.services import duplicate_address_matches


class AddressLookupTests(SimpleTestCase):
    def test_common_paste_formats_find_the_same_winnipeg_home(self):
        expected = manitoba_addresses('89 Youngstown Road', winnipeg_only=True)
        for query in (
            '89Youngstown Rd', '#89 Youngstown', 'Youngstown Road 89',
            '89 Youngstown Rd, Winnipeg, MB, R3Y 2L9, Canada',
            '89 Youngstown Rd.\nWpg MB R3Y2L9', '89 Youngstown Road R3Y 2L9',
            '89 Youngstown Road, MB', '89 Youngstown Road,Winnipeg,MB,Canada',
            '89 Youngstown Rd, MB R3Y-2L9',
        ):
            with self.subTest(query=query):
                self.assertEqual(manitoba_addresses(query, winnipeg_only=True), expected)
        self.assertFalse(manitoba_addresses('89 Youngstown Road, Brandon, MB', winnipeg_only=True))

    def test_pasted_suite_numbers_are_kept_separate_from_the_building(self):
        expected = manitoba_addresses('102-123 Main Street', winnipeg_only=True)
        self.assertEqual(expected[0]['postal_code'], 'R3C 1A3')
        for query in ('102 – 123 Main St', 'Unit 102-123 Main St', '102 123 Main St',
                      '123 Main St, Suite #102 Winnipeg MB', '123 Main Street Apt. 102, Winnipeg, MB'):
            with self.subTest(query=query):
                self.assertEqual(manitoba_addresses(query, winnipeg_only=True), expected)
        self.assertFalse(manitoba_addresses('102-123 Main St Apt 101', winnipeg_only=True))

    def test_street_variants_keep_directions_and_avoid_city_prefix_matches(self):
        for query, address in (
            ('111 Saint Annes Rd', "111 St. Anne's Road"),
            ('111 St. Anne’s Rd.', "111 St. Anne's Road"),
            ('108 Harvard W, Winnipeg MB', '108 Harvard Avenue W'),
            ('108 Harvard Ave West Winnipeg MB', '108 Harvard Avenue W'),
            ('245 Tanager Trl', '245 Tanager Trail'),
            ('166 Manitoba', '166 Manitoba Avenue'),
            ('856A Winnipeg', '856A Winnipeg Avenue'),
            ('4ABCD5-1475 Clarence Ave', '4ABCD5-1475 Clarence Avenue'),
        ):
            with self.subTest(query=query):
                self.assertEqual(manitoba_addresses(query, winnipeg_only=True)[0]['address'], address)
        self.assertFalse(manitoba_addresses('89 Youngstown Road W', winnipeg_only=True))

    def test_additional_block_and_unit_hints_require_an_explicit_choice(self):
        for address, code in [('1 Oakfield Place', 'R3R 2Z6'), ('211-1152 Court Avenue', 'R2P 2S9')]:
            with self.subTest(address=address):
                result = address_options(address, [])['results'][0]
                self.assertEqual(result['address'], address)
                self.assertEqual(result['postal_code'], '')
                self.assertEqual(result['possible_code'], code)
                saved = dict(result, postal_code=code)
                self.assertEqual(address_options(address, [saved])['results'], [result])
        self.assertNotIn('possible_code', address_options('42 Shrike Street', [])['results'][0])

    def test_reviewed_estimates_only_apply_to_matching_gaps_without_conflicts(self):
        homes = {'10': [['1', ''], ['2', '']], '11': [['', 'R3Y0B2']],
                 '12': [['', '']], '13': [['', '']], '14': [['', '']], '16': [['', 'R3Y0B2'], ['3', '']]}
        with TemporaryDirectory() as root:
            register, output, skip, additions = [Path(root, name) for name in ('in.gz', 'out.gz', 'skip.csv', 'add.csv')]
            with gzip.open(register, 'wt') as source:
                source.write(f'Example Road\tWinnipeg\t{json.dumps(homes)}\n')
            skip.write_text('Address\n12 Example Road\n')
            additions.write_text(
                'Address,Possible postal code\n1-10 Example Road,r3y 0b2\n11 Example Road,R2G2B9\n'
                '12 Example Road,R3Y0B2\n13 Example Road,R3Y0B2\n13 Example Road,R2G2B9\n'
                '14 Example Road,M5V3A8\n3-16 Example Road,R2G2B9\n999 Example Road,R3Y0B2\n'
            )
            with patch.multiple(build_possible_codes, REGISTER=register, POSSIBLE=output):
                build_possible_codes.build(skip, additions)
            with gzip.open(output, 'rt') as result:
                self.assertEqual(result.readlines(), ['1-10 Example Road\tR3Y0B2\n'])

    def test_possible_codes_require_consistent_evidence_and_never_chain(self):
        homes = {
            '2': [['', 'R3Y0B2']], '3': [['', 'R3Y0B1']], '4': [['', ''], ['2', '']],
            '6': [['', 'R3Y0B2']], '6A': [['', '']], '7': [['', '']],
            '8': [['', '']], '10': [['', 'R3Y0B1']], '12': [['1', 'R3Y0B2'], ['2', 'R3Y0B1'], ['3', '']],
            '14': [['', 'R3Y0B1'], ['1', '']], '16': [['', '']], '120': [['', 'R3Y0B1']],
        }
        self.assertEqual(list(street_suggestions(homes)), [
            ('4', '', 'R3Y0B2'), ('6A', '', 'R3Y0B2'), ('14', '1', 'R3Y0B1'),
        ])
        self.assertEqual(homes['4'][0][1], '')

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
        self.assertEqual(manitoba_addresses('42 Abbeydale')[0]['postal_code'], '')
        self.assertEqual(manitoba_addresses('277 moonlight')[0]['postal_code'], 'R3Y 2N1')
        self.assertEqual(manitoba_addresses('277 moonlight')[0]['address'], '277 Moonlight Bay')

    def test_local_verified_codes_only_fill_matching_blank_addresses_and_units(self):
        with TemporaryDirectory() as root:
            register = Path(root, 'register.gz')
            verified = Path(root, 'verified.csv')
            homes = {'10': [['', ''], ['1', ''], ['2', '']], '11': [['', 'R3Y2L9']],
                     '12': [['', '']], '13': [['', '']], '14': [['', '']]}
            with gzip.open(register, 'wt') as out:
                for city in ('Winnipeg', 'Brandon'):
                    out.write(f'Example Road\t{city}\t{json.dumps(homes)}\n')
            self.assertEqual(json.loads(_streets(register, Path(root, 'missing.csv'))[0][-1]), homes)
            verified.write_text(
                'Address,City,Province,Postal Code\n'
                '10 Example Road,Winnipeg,MB,R3N 1P3\n1-10 Example Road,Winnipeg,MB,R2N1S2\n'
                '11 Example Road,Winnipeg,MB,R3N1P3\n12 Example Road,Winnipeg,MB,R2N1S2\n'
                '12 Example Road,Winnipeg,MB,R3N1P3\n13 Example Road,Brandon,MB,R2N1S2\n'
                '14 Example Road,Winnipeg,MB,invalid\n15 Example Road,Winnipeg,MB,R2N1S2\n'
            )
            winnipeg, brandon = _streets(register, verified)
            self.assertEqual(json.loads(brandon[-1]), homes)
            self.assertEqual(json.loads(winnipeg[-1]), {
                **homes, '10': [['', 'R3N1P3'], ['1', 'R2N1S2'], ['2', '']],
            })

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

    def test_public_works_codes_require_the_same_unit_and_direction(self):
        streets = defaultdict(lambda: defaultdict(set))
        suites = streets["St. Mary's Road W", 'Winnipeg']['10']
        suites.add(('4', 'R3Y2L9'))
        with TemporaryDirectory() as root:
            addresses = Path(root, 'addresses.csv')
            addresses.write_text(
                'street_number,street_number_suffix,street_name,street_type,street_direction,unit_type,unit_number\n'
                '10,,ST MARYS,RD,W,,\n'
                + ''.join(f'10,,ST MARYS,RD,W,Unit,{unit}\n' for unit in ('1', '2', '3', '4', '1-2'))
            )
            public = Path(root, 'public.csv')
            public.write_text(
                "address,postal_code\n10 ST MARY'S RD W,R2N 1S2\n"
                "10 ST MARY'S RD W UNIT 1,R3N 1P3\n10 ST MARYS RD E UNIT 2,R3N 1P3\n"
                "10 ST MARY'S RD W UNIT 3,R3N 1P3\n10 ST MARYS RD W UNIT 3,R2N 1S2\n"
                "10 ST MARY'S RD W UNIT 4,R3N 1P3\n10 ST MARYS RD W UNIT 1&2,R3N 1P3\n"
            )
            add_winnipeg(streets, addresses, civic_codes([public]))
        self.assertEqual(suites, {('', 'R2N1S2'), ('1', 'R3N1P3'), ('2', ''), ('3', ''),
                                  ('4', 'R3Y2L9'), ('1-2', '')})

    def test_city_and_mailing_address_formats_select_the_same_unit(self):
        for query in ('1-188 Centennial St', 'Unit 1, 188 Centennial Street', '#1 188 Centennial',
                      '188 Centennial St Unit 1', '188 Centennial St, Apt. 1, Winnipeg, MB, Canada'):
            with self.subTest(query=query):
                row = address_options(query, [])['results'][0]
                self.assertEqual((row['address'], row['postal_code']), ('1-188 Centennial Street', 'R3N 1P3'))
        self.assertEqual(manitoba_addresses('1-188 Centennial St Unit 2'), [])
        saved = dict(manitoba_addresses('1-4-100 Bismarck Street')[0],
                     address='1&4-100 Bismarck Street', postal_code='R3Y 2L9')
        self.assertEqual(address_options('1-4-100 Bismarck', [saved])['results'][0]['postal_code'], '')

    def test_exact_street_direction_suffix_and_compound_suite_searches(self):
        for query, address, code in (
            ('108 Harvard Ave W', '108 Harvard Avenue W', 'R2C 1Y2'),
            ('108 Harvard Avenue West', '108 Harvard Avenue W', 'R2C 1Y2'),
            ('108 Harvard Avenue', '108 Harvard Avenue', 'R3M 0K4'),
            ('3311 A Roblin Blvd', '3311A Roblin Boulevard', 'R3R 0C2'),
            ('89 1/2 Helmsdale Ave', '89 1/2 Helmsdale Avenue', 'R2K 0V6'),
            ('7&8-45 Beghin Ave', '7&8-45 Beghin Avenue', 'R2J 4B9'),
            ('1-2-1361 Border St', '1-2-1361 Border Street', 'R3H 0N1'),
            ('15 Coopers Town Rd', "15 Cooper's Town Road", 'R3Y 2E3'),
            ('2 Briar Cliff Bay', '2 Briarcliff Bay', 'R3T 3H7'),
            ('101-155 des Hivernants Boul N', '101-155 des Hivernants Boulevard N', 'R3X 0L9'),
        ):
            with self.subTest(query=query):
                rows = address_options(query, [])['results']
                self.assertEqual((rows[0]['address'], rows[0]['postal_code']), (address, code))
                self.assertEqual(sum(row['address'] == address for row in rows), 1)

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

    def test_pasted_code_is_scoped_to_an_exact_missing_address_and_one_request(self):
        pasted = '110-1008 ADAMAR RD\nWINNIPEG MB R0A 0A0'
        row = address_options(pasted, [])['results'][0]
        self.assertEqual((row['address'], row['postal_code']), ('110-1008 Adamar Road', 'R0A 0A0'))
        self.assertEqual(address_options('110-1008 Adamar', [])['results'][0]['postal_code'], '')
        self.assertEqual(address_options('89 Youngstown Rd, Winnipeg MB R0A 0A0', [])['results'][0]['postal_code'],
                         'R3Y 2L9')
        for query in ('42 Abbeydale, Winnipeg MB R0A 0A0', '42 Abbeydale Cres, Winnipeg MB R0D 0D0'):
            self.assertEqual(address_options(query, [])['results'][0]['postal_code'], '')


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
            self.assertEqual(response.json(), {'results': manitoba_addresses('111 Nut')})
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

    def test_exact_paste_and_saved_addresses_do_not_confuse_houses_or_units(self):
        self.client.force_login(self.agent.user)
        for query in ('111 Nutley Cir., Winnipeg, MB, Canada', '111Nutley Circle', '111 Nutley Circle R2N 1S2'):
            row = self.client.get(self.url, {'q': query, 'exact': '1'}).json()['results'][0]
            self.assertEqual((row['address'], row['postal_code']), ('111 Nutley Circle', 'R2N 1S2'))
        rows = self.client.get(self.url, {'q': '11 Nut'}).json()['results']
        self.assertNotIn('111 Nutley Cir', [row['address'] for row in rows])
        create_file(self.agent, '111 Nutley Circle', postal_code='R0A 0A0')
        rows = self.client.get(self.url, {'q': '111 Nut'}).json()['results']
        self.assertEqual(rows, manitoba_addresses('111 Nut'))
        for query in ('111 Nut', '111 Nutley Circle, Brandon, MB', '999-111 Nutley Circle'):
            self.assertFalse(self.client.get(self.url, {'q': query, 'exact': '1'}).json()['results'])

    def test_confirmation_requires_an_office_user_csrf_and_an_exact_public_gap(self):
        url = reverse('confirm_postal_code')
        data = dict(address='42 Abbeydale Crescent', city='Winnipeg', postal_code='R0A 0A0')
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.agent.user)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url, data).status_code, 405)
        for invalid in (dict(city='Brandon'), dict(postal_code='R0D 0D0'), dict(postal_code='M5V 3A8'),
                        dict(address='42 Abbeydale'), dict(address='99999 Imaginary Road'),
                        dict(address='89 Youngstown Road'), dict(address='12345-1008 Adamar Road')):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(url, {**data, **invalid}).status_code, 400)
        self.assertFalse(ConfirmedPostalCode.objects.exists())

    def test_office_confirmation_is_exact_audited_idempotent_and_does_not_edit_saved_records(self):
        url = reverse('confirm_postal_code')
        self.client.force_login(self.admin)
        data = dict(address='110-1008 Adamar Road', city='Winnipeg', postal_code='r0a0a0', previous_code='')
        original = create_file(self.agent, '110-1008 Adamar Road', postal_code='R0B 0B0')
        query = {'q': '1008 Adamar Rd Unit 110'}
        first = self.client.get(self.url, query).json()['results'][0]
        self.assertEqual((first['confirmed_code'], first['postal_code']), ('', 'R0B 0B0'))
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).json(), {'postal_code': 'R0A 0A0'})
        entry = ConfirmedPostalCode.objects.get()
        self.assertEqual(entry.confirmed_by, self.admin)
        audit = AuditLog.objects.get(action='postal_code_confirmed')
        self.assertNotIn('Adamar', audit.summary)
        first = self.client.get(self.url, query).json()['results'][0]
        self.assertEqual(first['confirmed_code'], 'R0A 0A0')
        data['postal_code'] = 'R0C 0C0'
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(url, {**data, 'previous_code': 'R0A 0A0'}).status_code, 200)
        original.refresh_from_db()
        self.assertEqual(original.postal_code, 'R0B 0B0')
        self.client.force_login(create_agent('another@example.test').user)
        row = self.client.get(self.url, query).json()['results'][0]
        self.assertEqual(row, dict(manitoba_addresses(query['q'])[0], postal_code='R0C 0C0'))
        self.assertIn(row, self.client.get(self.url, {'q': 'r0c0c0'}).json()['results'])
        other = self.client.get(self.url, {'q': '111-1008 Adamar Road'}).json()['results']
        self.assertEqual(other, manitoba_addresses('111-1008 Adamar Road'))

    def test_autofill_keeps_the_duplicate_warning_for_abbreviated_saved_addresses(self):
        result = manitoba_addresses('111 Nutley')[0]
        matches = duplicate_address_matches(result['address'], result['city'], result['postal_code'])
        self.assertEqual(matches, [self.file])
        self.assertEqual(duplicate_address_matches('1-111 Nutley Circle'), [])
        self.assertEqual(duplicate_address_matches(result['address'], 'Brandon'), [])

    def test_city_address_uses_only_unambiguous_authorized_postal_codes(self):
        other = create_agent('second@example.test')
        create_file(other, '42 Abbeydale Cres', postal_code='R0A 0A0')
        create_file(self.agent, '86 Abbeydale Crescent', postal_code='R0B 0B0')
        self.client.force_login(self.agent.user)
        query = {'q': '42 Abbey'}
        response = self.client.get(self.url, query).json()
        self.assertEqual(response, {'results': [dict(manitoba_addresses('42 Abbey')[0], possible_code='R3Y 0B2')]})
        create_file(self.agent, '42 Abbeydale Crescent', postal_code='R0C0C0')
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual([r['postal_code'] for r in rows], ['R0C 0C0'])
        self.client.force_login(self.admin)
        rows = self.client.get(self.url, query).json()['results']
        self.assertEqual(rows[0]['postal_code'], '')
        self.assertNotIn('possible_code', rows[0])
        self.assertEqual(manitoba_addresses('42 Abbey')[0]['postal_code'], '')

    def test_using_a_possible_code_does_not_publish_or_confirm_it(self):
        query = {'q': '42 Abbey'}
        create_file(self.agent, '42 Abbeydale Cres', postal_code='R3Y0B2')
        for user in (self.agent.user, self.admin):
            self.client.force_login(user)
            rows = self.client.get(self.url, query).json()['results']
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]['postal_code'], rows[0]['possible_code']), ('', 'R3Y 0B2'))
            self.assertNotIn('possible_code', self.client.get(self.url, {'q': '89 Young'}).json()['results'][0])
            self.assertNotIn('possible_code', self.client.get(self.url, {'q': '110-1008 Adamar'}).json()['results'][0])
        self.assertFalse(ConfirmedPostalCode.objects.exists())
        self.assertEqual(self.client.post(reverse('confirm_postal_code'), {
            'address': '42 Abbeydale Crescent', 'city': 'Winnipeg', 'postal_code': 'R3Y 0B2',
        }).status_code, 200)
        self.client.force_login(self.agent.user)
        row = self.client.get(self.url, query).json()['results'][0]
        self.assertEqual(row['postal_code'], 'R3Y 0B2')
        self.assertNotIn('possible_code', row)

    def test_saved_codes_match_full_address_abbreviation_and_unit_order(self):
        create_file(self.agent, '42 Abbeydale Cres', postal_code='R0A0A0')
        create_file(self.agent, '42 Abbeydale Crescent', status='void', postal_code='R0B0B0')
        create_file(self.agent, '1008 Adamar Rd Unit 110', postal_code='R0C0C0')
        create_file(self.agent, '1008 Adamar Road', postal_code='R0E0E0')
        create_file(self.agent, '111-1008 Adamar Road', postal_code='R0G0G0')
        other = create_agent('other-postal@example.test')
        create_file(other, 'Unit 110, 1008 Adamar Road', postal_code='R0H0H0')
        self.client.force_login(self.agent.user)
        for query, expected in (('42 Abbeydale Crescent, Winnipeg, MB, Canada', 'R0A 0A0'),
                                ('110-1008 Adamar Road', 'R0C 0C0'), ('1008 Adamar Rd #110', 'R0C 0C0')):
            rows = self.client.get(self.url, {'q': query}).json()['results']
            self.assertEqual([row['postal_code'] for row in rows], [expected])
        self.client.force_login(self.admin)
        rows = self.client.get(self.url, {'q': '110-1008 Adamar Road'}).json()['results']
        self.assertEqual(rows[0]['postal_code'], '')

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
                    self.assertNotContains(page, 'data-postal-check')
                    self.assertNotContains(page, 'canadapost-postescanada.ca')
                    self.assertContains(page, 'data-postal-possible')
                    if user == self.admin:
                        self.assertContains(page, 'data-postal-confirm')
                    else:
                        self.assertNotContains(page, 'data-postal-confirm')
                    self.assertNotContains(page, 'Statistics Canada')
                    self.assertNotContains(page, 'Open Government Licence')
                    self.assertNotContains(page, 'data-map-fallback')
                    self.assertNotContains(page, 'Check Google Maps')
