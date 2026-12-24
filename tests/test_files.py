import re
from datetime import date

from django.test import TestCase

from core.money import to_cents
from core.models import AuditLog
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.forms import TransactionFileForm
from transactions.models import TransactionFile


class FileNumberTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('files@cbelite.ca')
        self.client.force_login(self.admin)

    def test_file_numbers_are_sequential_unique_and_immutable(self):
        first = create_file(self.agent, '11 First Street')
        second = create_file(self.agent, '12 Second Street')
        self.assertRegex(first.file_number, r'^CBE-\d{6}$')
        self.assertNotEqual(first.file_number, second.file_number)

        response = self.client.post(f'/files/{first.pk}/edit/', file_form_payload(
            self.agent, address='11 First Street', file_number='CBE-999999'
        ))
        self.assertRedirects(response, f'/files/{first.pk}/')
        first.refresh_from_db()
        self.assertNotEqual(first.file_number, 'CBE-999999')

    def test_new_file_through_admin_form(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='33 Created Crescent'
        ))
        self.assertEqual(response.status_code, 302)
        created = TransactionFile.objects.get(address='33 Created Crescent')
        self.assertRegex(created.file_number, r'^CBE-\d{6}$')
        self.assertEqual(created.agent, self.agent)

    def test_admin_can_enter_a_custom_file_number(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='55 Custom Number Way', file_number='a-1042',
        ))
        self.assertEqual(response.status_code, 302)
        created = TransactionFile.objects.get(address='55 Custom Number Way')
        self.assertEqual(created.file_number, 'A-1042')

    def test_add_form_shows_the_optional_file_number_field(self):
        page = self.client.get('/files/add/')
        self.assertContains(page, 'name="file_number"')
        self.assertContains(page, 'Leave blank to use the next number automatically')

    def test_file_forms_no_longer_show_the_office_selector(self):
        page = self.client.get('/files/add/')
        self.assertNotContains(page, 'name="office"')
        file = create_file(self.agent, '68 No Office Lane')
        edit_page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertNotContains(edit_page, 'name="office"')

    def test_edit_form_shows_the_number_as_permanent(self):
        file = create_file(self.agent, '66 Permanent Lane')
        page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(page, 'File numbers are permanent and cannot be changed.')
        self.assertNotContains(page, 'name="file_number"')

    def test_duplicate_file_number_is_rejected_case_insensitively(self):
        create_file(self.agent, '77 First Custom Lane', file_number='CBE-000123')
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='78 Duplicate Lane', file_number='cbe-000123',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already in use')
        self.assertFalse(TransactionFile.objects.filter(address='78 Duplicate Lane').exists())

    def test_invalid_file_number_format_is_rejected(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='79 Invalid Lane', file_number='bad space',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'letters, numbers')
        self.assertFalse(TransactionFile.objects.filter(address='79 Invalid Lane').exists())

    def test_auto_number_skips_a_number_an_admin_already_used(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='80 Admin Sequence Lane', file_number='CBE-000001',
        ))
        self.assertEqual(response.status_code, 302)
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='81 Auto Sequence Lane',
        ))
        self.assertEqual(response.status_code, 302)
        created = TransactionFile.objects.get(address='81 Auto Sequence Lane')
        self.assertNotEqual(created.file_number, 'CBE-000001')

    def test_sale_price_on_add_and_edit_form_uses_cents_and_preserves_when_omitted(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='44 Sale Price Lane', sale_price='350000.00'
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='44 Sale Price Lane')
        self.assertEqual(file.sale_price_cents, to_cents('350000.00'))

        page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(page, 'name="sale_price"')
        self.assertContains(page, '350000.00')

        payload = file_form_payload(self.agent, address='44 Sale Price Lane')
        payload.pop('sale_price')
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.sale_price_cents, to_cents('350000.00'))

        response = self.client.post(f'/files/{file.pk}/edit/', {
            **payload, 'sale_price': '',
        })
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertIsNone(file.sale_price_cents)

    def test_list_price_on_add_and_edit_form_uses_cents_and_preserves_when_omitted(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='45 List Price Lane', list_price='399000.00'
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='45 List Price Lane')
        self.assertEqual(file.list_price_cents, to_cents('399000.00'))
        self.assertEqual(file.sale_price_cents, to_cents('500000.00'))

        page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(page, 'name="list_price"')
        self.assertContains(page, '399000.00')
        # The compact deal sheet groups List price before Sale price.
        self.assertLess(
            page.content.index(b'name="list_price"'),
            page.content.index(b'name="sale_price"'),
        )

        payload = file_form_payload(self.agent, address='45 List Price Lane')
        self.client.post(f'/files/{file.pk}/edit/', payload)
        file.refresh_from_db()
        self.assertEqual(file.list_price_cents, to_cents('399000.00'))

        self.client.post(f'/files/{file.pk}/edit/', {**payload, 'list_price': ''})
        file.refresh_from_db()
        self.assertIsNone(file.list_price_cents)

    def test_edit_file_form_updates_core_fields_and_preserves_details_tab_fields(self):
        file = create_file(
            self.agent, '66 Edit All Lane',
            trust_balance_cents=to_cents('12500'), payout_date=date(2026, 12, 1),
        )
        page = self.client.get(f'/files/{file.pk}/edit/')
        for name in (
            'mls_no', 'agent', 'representation', 'type', 'comments',
            'sale_price', 'status',
        ):
            with self.subTest(field=name):
                self.assertContains(page, f'name="{name}"')
        self.assertNotContains(page, 'name="trust_balance"')
        self.assertNotContains(page, 'name="payout_date"')
        self.assertContains(page, 'Internal Comments')
        self.assertContains(page, 'Condominium')
        self.assertContains(page, 'Trust cheque and deposit records are managed from the Trust tab.')
        self.assertLess(
            page.content.index(b'name="postal_code"'),
            page.content.index(b'name="sale_price"'),
        )

        payload = file_form_payload(
            self.agent, address='66 Edit All Lane', mls_no='4567823456',
            status='sold', type='condo', representation='dual',
            comments='Optional note', sale_price='450000',
            trust_balance='99999', payout_date='2020-01-01',
        )
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.mls_no, '4567823456')
        self.assertEqual(file.status, 'sold')
        self.assertEqual(file.type, 'condo')
        self.assertEqual(file.representation, 'dual')
        self.assertEqual(file.comments, 'Optional note')
        self.assertEqual(file.sale_price_cents, to_cents('450000'))
        # These fields are no longer part of this form; stale POST values are ignored.
        self.assertEqual(file.trust_balance_cents, to_cents('12500'))
        self.assertEqual(str(file.payout_date), '2026-12-01')

        payload = file_form_payload(self.agent, address='66 Edit All Lane')
        payload.pop('sale_price')
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.comments, 'Optional note')
        self.assertEqual(file.sale_price_cents, to_cents('450000'))


class ConditionalFieldTests(TestCase):
    def setUp(self):
        self.agent = create_agent('conditional@cbelite.ca')

    def test_buyer_file_rejects_seller_fields(self):
        form = TransactionFileForm(file_form_payload(
            self.agent, representation='buyer',
            list_date='2026-10-01', date_cheque_received='2026-10-02',
            cheque_amount='5000', date_cheque_deposited='2026-10-03',
        ))
        self.assertFalse(form.is_valid())
        self.assertTrue(any(
            'Seller cheque and listing fields' in error
            for error in form.errors.get('__all__', [])
        ))
        self.assertEqual(TransactionFile.objects.count(), 0)

    def test_list_date_can_be_blank_on_seller_and_dual_files(self):
        for side in ('seller', 'dual'):
            with self.subTest(side=side):
                form = TransactionFileForm(file_form_payload(
                    self.agent, representation=side, list_date='', list_price='425000',
                ))
                self.assertTrue(form.is_valid(), form.errors)
                self.assertIsNone(form.save().list_date)

    def test_seller_and_dual_files_accept_seller_fields(self):
        for representation in ('seller', 'dual'):
            with self.subTest(representation=representation):
                form = TransactionFileForm(file_form_payload(
                    self.agent, representation=representation,
                    list_date='2026-10-01', date_cheque_received='2026-10-02',
                    cheque_amount='5000', date_cheque_deposited='2026-10-03',
                ))
                self.assertTrue(form.is_valid(), form.errors)
                file = form.save(commit=False)
                file.file_number = f'CBE-{900 + len(representation)}'
                file.save()
                self.assertEqual(file.trust_balance_cents, to_cents('5000'))
                self.assertTrue(file.show_seller_fields)

    def test_switching_between_seller_and_dual_preserves_all_entered_values(self):
        admin = create_admin()
        self.client.force_login(admin)
        payload = file_form_payload(
            self.agent, address='55 Shared Lane', representation='seller',
            list_date='2026-09-01', offer_date='2026-09-02',
            condition_removal_date='2026-09-03', possession_date='2026-09-04',
            date_cheque_received='2026-09-05', cheque_amount='4200',
            date_cheque_deposited='2026-09-06',
        )
        self.assertEqual(self.client.post('/files/add/', payload).status_code, 302)
        file = TransactionFile.objects.get(address='55 Shared Lane')

        response = self.client.post(f'/files/{file.pk}/edit/', {
            **payload, 'representation': 'dual',
        })
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.representation, 'dual')
        self.assertEqual(str(file.list_date), '2026-09-01')
        self.assertEqual(str(file.offer_date), '2026-09-02')
        self.assertEqual(str(file.condition_removal_date), '2026-09-03')
        self.assertEqual(str(file.possession_date), '2026-09-04')
        self.assertEqual(str(file.date_cheque_received), '2026-09-05')
        self.assertEqual(file.trust_balance_cents, to_cents('4200'))
        self.assertEqual(str(file.date_cheque_deposited), '2026-09-06')

    def test_changing_representation_never_erases_saved_data(self):
        admin = create_admin()
        self.client.force_login(admin)
        file = create_file(
            self.agent, '44 Keep Avenue', representation='seller',
            list_date='2026-09-01', cheque_amount_cents=to_cents('4200'),
            date_cheque_received='2026-09-02',
        )
        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent, address='44 Keep Avenue', representation='buyer',
            list_date='2026-09-01', date_cheque_received='2026-09-02',
            cheque_amount='4200', date_cheque_deposited='',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.representation, 'buyer')
        self.assertEqual(str(file.list_date), '2026-09-01')
        self.assertEqual(file.trust_balance_cents, to_cents('4200'))

    def test_file_form_markup_contains_conditional_sections(self):
        admin = create_admin()
        self.client.force_login(admin)
        page = self.client.get('/files/add/')
        self.assertContains(page, 'data-conditional-section data-rep="buyer,dual"')
        self.assertContains(page, 'data-conditional-section data-rep="seller,dual"')
        self.assertNotContains(page, 'Seller / Dual details')
        self.assertContains(page, 'Trust cheque record')
        self.assertContains(page, 'Trust date cheque received')
        self.assertContains(page, 'Trust cheque amount')
        self.assertContains(page, 'Trust date cheque deposited')
        self.assertContains(page, 'Choose whether one agent covers both sides or two CB Elite agents split the sides.')
        self.assertContains(page, 'data-dual-mode-section')

        html = page.content.decode()
        for field_id in (
            'id_offer_date', 'id_condition_removal_date', 'id_possession_date',
        ):
            self.assertIn(f'id="{field_id}"', html)

        main, extra = html.split('data-extra-details', 1)
        self.assertIn('List date (optional)', main)
        self.assertLess(main.index('id="id_list_price"'), main.index('id="id_list_date"'))
        self.assertNotIn('id="id_list_date"', extra)
        field_ids = [
            'id_opening_cheque_date', 'id_cheque_amount', 'id_date_cheque_received',
            'id_date_cheque_deposited', 'id_opening_payer', 'id_opening_scan',
        ]
        positions = [extra.index(f'id="{field_id}"') for field_id in field_ids]
        self.assertEqual(positions, sorted(positions))

    def test_agent_pickers_sit_below_representation(self):
        admin = create_admin()
        self.client.force_login(admin)
        html = self.client.get('/files/add/').content.decode()

        before_agents = html.split('id="agents"', 1)[0]
        self.assertNotIn('id="id_agent"', before_agents)
        self.assertIn('name="representation"', before_agents)

        agents_section = html.split('id="agents"', 1)[1]
        self.assertIn('data-agent-single', agents_section)
        self.assertIn('data-agent-pair hidden', agents_section)
        positions = [
            agents_section.index('name="dual_agent_mode"'),
            agents_section.index('id="id_agent"'),
            agents_section.index('id="id_buyer_agent"'),
            agents_section.index('id="id_seller_agent"'),
        ]
        self.assertEqual(positions, sorted(positions))

    def test_optional_dates_including_possession_may_be_blank_at_creation(self):
        form = TransactionFileForm(file_form_payload(
            self.agent, representation='buyer', offer_date='',
            condition_removal_date='',
        ))
        self.assertTrue(form.is_valid(), form.errors)
        missing = TransactionFileForm(file_form_payload(
            self.agent, representation='buyer', possession_date='',
        ))
        self.assertTrue(missing.is_valid(), missing.errors)
        self.assertIsNone(missing.cleaned_data['possession_date'])


class FileSearchAndDetailsTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('search@cbelite.ca')
        self.file_a = create_file(self.agent, '100 Maple Street', status='active')
        self.file_b = create_file(self.agent, '200 Oak Avenue', status='sold')
        self.client.force_login(self.admin)

    def test_search_by_number_address_and_status_filter(self):
        self.assertContains(self.client.get(f'/files/?q={self.file_a.file_number}'), '100 Maple Street')
        self.assertNotContains(self.client.get(f'/files/?q={self.file_a.file_number}'), '200 Oak Avenue')
        self.assertContains(self.client.get('/files/?q=Oak'), '200 Oak Avenue')
        self.assertContains(self.client.get('/files/?status=sold'), '200 Oak Avenue')
        self.assertNotContains(self.client.get('/files/?status=sold'), '100 Maple Street')
        self.assertContains(self.client.get('/files/?q=nothing-matches'), 'No matching files')

    def test_search_results_are_htmx_replaced_without_nesting(self):
        page = self.client.get('/files/')
        self.assertEqual(page.content.decode().count('id="results"'), 1)
        self.assertContains(page, 'hx-select="#results"')
        self.assertContains(page, 'hx-swap="outerHTML"')

    def test_every_row_and_card_opens_its_own_file(self):
        page = self.client.get('/files/')
        html = page.content.decode()
        for file in (self.file_a, self.file_b):
            # One desktop row and one mobile card per file.
            self.assertEqual(
                html.count(f'data-row-href="/files/{file.pk}/"'), 2
            )
        self.assertContains(page, 'tabindex="0"')
        self.assertContains(page, 'role="link"')
        self.assertContains(page, 'cursor-pointer')

    def test_the_action_column_and_open_file_link_are_gone(self):
        page = self.client.get('/files/')
        self.assertNotContains(page, '>Action<')
        self.assertNotContains(page, 'Open File')

    def test_search_parameters_are_preserved_in_pagination_links(self):
        for index in range(20):
            create_file(self.agent, f'Paged {index} Road')
        response = self.client.get('/files/?status=active&q=Paged')
        self.assertContains(response, 'status=active')
        self.assertContains(response, 'q=Paged')

    def test_details_tab_uses_saved_values_and_escapes_comments(self):
        self.file_a.sale_price_cents = to_cents('485000')
        self.file_a.list_price_cents = to_cents('499000')
        self.file_a.comments = '<script>alert(1)</script>'
        self.file_a.save()
        page = self.client.get(f'/files/{self.file_a.pk}/')
        self.assertContains(page, '$485,000.00 CAD')
        self.assertContains(page, '$499,000.00 CAD')
        # Payout figures live with Billing/Payout, not Details.
        self.assertNotContains(page, 'Expected Agent Payout')
        self.assertNotContains(page, 'Trust deposit record')
        self.assertNotContains(page, '>Trust Balance<')
        self.assertNotContains(page, 'unit to be confirmed')
        self.assertNotContains(page, '<script>alert(1)</script>')
        self.assertContains(page, '&lt;script&gt;')

        edit_page = self.client.get(f'/files/{self.file_a.pk}/?tab=details&file_edit=1')
        self.assertContains(edit_page, 'name="list_price"')
        self.assertContains(edit_page, '499000.00')
        self.assertNotContains(edit_page, 'name="expected_agent_payout"')

    def test_buyer_details_allow_an_empty_trust_deposit(self):
        response = self.client.post(f'/files/{self.file_a.pk}/details/', {
            'sale_price': '485000.00',
            'list_price': '',
            'expected_agent_payout': '',
            'payout_date': '',
            'comments': '',
        })
        self.assertRedirects(response, f'/files/{self.file_a.pk}/?tab=details&edit=1')
        self.file_a.refresh_from_db()
        self.assertIsNone(self.file_a.trust_balance_cents)
        edit_page = self.client.get(f'/files/{self.file_a.pk}/?tab=details&file_edit=1')
        self.assertNotContains(edit_page, 'name="trust_balance"')

    def test_details_endpoint_is_post_only(self):
        self.assertEqual(self.client.get(f'/files/{self.file_a.pk}/details/').status_code, 405)

    def test_open_file_shows_only_visible_tabs(self):
        page = self.client.get(f'/files/{self.file_a.pk}/')
        tabs = re.findall(
            r'<a class="tab[^"]*"[^>]*href="\?tab=[^"]+"[^>]*>([^<]+)</a>',
            page.content.decode(),
        )
        self.assertEqual(tabs, ['Details', 'Contacts', 'Billing', 'Trust'])

    def test_active_tab_is_marked_for_assistive_tech(self):
        page = self.client.get(f'/files/{self.file_a.pk}/?tab=contacts')
        self.assertContains(page, 'href="?tab=contacts" aria-current="page"')
        self.assertNotContains(page, 'href="?tab=details" aria-current="page"')

    def test_file_header_shows_sale_price_under_address(self):
        self.file_a.sale_price_cents = to_cents('485000')
        self.file_a.save(update_fields=['sale_price_cents'])

        page = self.client.get(f'/files/{self.file_a.pk}/')
        header = re.search(
            r'<h1[^>]*>100 Maple Street</h1>(.*?)</header>',
            page.content.decode(),
            re.S,
        )
        self.assertIsNotNone(header)
        self.assertIn('Sale Price:', header.group(1))
        self.assertIn('$485,000.00 CAD', header.group(1))

        self.file_a.sale_price_cents = None
        self.file_a.save(update_fields=['sale_price_cents'])
        page = self.client.get(f'/files/{self.file_a.pk}/')
        header = re.search(
            r'<h1[^>]*>100 Maple Street</h1>(.*?)</header>',
            page.content.decode(),
            re.S,
        )
        self.assertIn('Not entered', header.group(1))


class LiveSuggestionTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('suggest@cbelite.ca')
        self.client.force_login(self.admin)

    def test_file_suggestions_are_admin_only_and_live(self):
        file = create_file(self.agent, '900 Suggestion Street')
        response = self.client.get('/file-suggestions/?q=Suggestion')
        self.assertEqual(response.status_code, 200)
        results = response.json()['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['address'], '900 Suggestion Street')
        self.assertEqual(results[0]['file_number'], file.file_number)
        self.assertEqual(results[0]['url'], f'/files/{file.pk}/')
        self.assertEqual(self.client.get('/file-suggestions/?q=S').json()['results'], [])

        self.client.force_login(self.agent.user)
        self.assertEqual(self.client.get('/file-suggestions/?q=Suggestion').status_code, 403)

    def test_address_suggestions_deduplicate_and_include_postal_codes(self):
        create_file(self.agent, '10 Same Street', city='Winnipeg', postal_code='R3C 1A1')
        from contacts.models import Contact
        Contact.objects.create(
            first_name='Same', last_name='Person', address='10 Same Street',
            city='Winnipeg', postal_code='R3C 1A1',
        )
        response = self.client.get('/address-suggestions/?q=Same Street')
        results = response.json()['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['address'], '10 Same Street')
        self.assertEqual(results[0]['postal_code'], 'R3C 1A1')
        self.assertEqual(self.client.get('/address-suggestions/?q=Sa').json()['results'], [])

        self.client.force_login(self.agent.user)
        agent_response = self.client.get('/address-suggestions/?q=Same')
        self.assertEqual(agent_response.status_code, 200)
        self.assertEqual(
            agent_response.json()['results'][0]['address'], '10 Same Street',
        )
        other = create_agent('addr.other@cbelite.ca')
        create_file(other, '11 Unrelated Street', city='Winnipeg', postal_code='R3C 9Z9')
        hidden = self.client.get('/address-suggestions/?q=Unrelated')
        self.assertEqual(hidden.json()['results'], [])

    def _assert_suggestions_are_not_clipped(self, page, hook):
        html = page.content.decode()
        start = html.rfind('<section', 0, html.index(hook))
        self.assertNotEqual(start, -1)
        section_tag = html[start:html.index('>', start)]
        self.assertNotIn('overflow-hidden', section_tag)

    def test_overview_exposes_live_suggestion_hooks(self):
        page = self.client.get('/overview/')
        self.assertContains(page, 'data-file-suggest')
        self.assertContains(page, '/file-suggestions/')
        self.assertContains(page, 'data-typeahead-menu')
        self._assert_suggestions_are_not_clipped(page, 'data-file-suggest')

    def test_file_form_exposes_address_autocomplete_hooks(self):
        page = self.client.get('/files/add/')
        self.assertContains(page, 'data-address-suggest')
        self.assertContains(page, '/address-suggestions/')
        self._assert_suggestions_are_not_clipped(page, 'data-address-suggest')

    def test_agent_picker_has_a_visible_suggestion_menu(self):
        page = self.client.get('/files/add/')
        self.assertContains(page, 'data-agent-combo')
        self.assertContains(page, 'data-combo-search')
        html = page.content.decode()
        start = html.index('data-agent-combo')
        end = html.index('</select>', start)
        self.assertIn('data-typeahead-menu', html[start:end])
        self._assert_suggestions_are_not_clipped(page, 'data-agent-combo')


class FinalizationGateTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('finalize.gate@cbelite.ca')
        self.client.force_login(self.admin)

    def test_new_files_start_pending_and_hide_billing(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='10 Pending Lane', status='pending',
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='10 Pending Lane')
        self.assertEqual(file.status, 'pending')

        page = self.client.get(f'/files/{file.pk}/')
        self.assertContains(page, 'Billing locked until this file is Finalized.')
        self.assertNotContains(page, '>Billing</a>')
        tabs = re.findall(
            r'<a class="tab[^"]*"[^>]*href="\?tab=[^"]+"[^>]*>([^<]+)</a>',
            page.content.decode(),
        )
        self.assertEqual(tabs, ['Details', 'Contacts', 'Trust'])

        response = self.client.get(f'/files/{file.pk}/billing/edit/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        response = self.client.post(f'/files/{file.pk}/billing/preview/', {})
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')

    def test_finalization_is_post_only_and_admin_only(self):
        file = create_file(self.agent, '11 Finalize Lane', status='pending')
        self.assertEqual(self.client.get(f'/files/{file.pk}/finalize/').status_code, 405)

        self.client.force_login(self.agent.user)
        response = self.client.post(f'/files/{file.pk}/finalize/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/admin-login/')
        file.refresh_from_db()
        self.assertEqual(file.status, 'pending')

        self.client.force_login(self.admin)
        response = self.client.post(f'/files/{file.pk}/finalize/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.status, 'active')
        self.assertTrue(AuditLog.objects.filter(action='File finalized for billing').exists())

        page = self.client.get(f'/files/{file.pk}/')
        self.assertContains(page, '>Billing</a>')
        self.assertNotContains(page, 'Billing locked until this file is Finalized.')


class TrustLedgerTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trust.ledger@cbelite.ca')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.agent, '20 Ledger Street', status='active', representation='seller',
        )

    def _details_payload(self, **extra):
        payload = {
            'sale_price': '',
            'list_price': '',
            'expected_agent_payout': '',
            'payout_date': '',
            'comments': '',
        }
        payload.update(extra)
        return payload

    def _record_payload(self, **extra):
        payload = {
            'trust_balance': '',
            'date_cheque_received': '',
            'date_cheque_deposited': '',
            'balance_received_date': '',
            'balance_deposited_date': '',
        }
        payload.update(extra)
        return payload

    def test_creation_amount_is_the_trust_deposit_in_the_record(self):
        self.client.post('/files/add/', file_form_payload(
            self.agent, address='22 Record Street', representation='seller',
            cheque_amount='12500.50',
        ))
        file = TransactionFile.objects.get(address='22 Record Street')
        self.assertEqual(file.trust_balance_cents, to_cents('12500.50'))

        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Preserved original records')
        self.assertContains(page, '$12,500.50 CAD')

    def test_general_details_form_no_longer_contains_record_fields(self):
        page = self.client.get(f'/files/{self.file.pk}/?tab=details&file_edit=1')
        self.assertContains(page, 'name="sale_price"')
        # Video 2 moves Expected Agent Payout to Billing; ordinary Edit File excludes it.
        self.assertNotContains(page, 'name="expected_agent_payout"')
        for field_name in (
            'trust_balance', 'date_cheque_received', 'date_cheque_deposited',
            'balance', 'balance_received_date', 'balance_deposited_date',
        ):
            self.assertNotContains(page, f'name="{field_name}"')

    def test_admin_can_edit_and_see_the_trust_deposit_record(self):
        response = self.client.post(f'/files/{self.file.pk}/trust-record/', self._record_payload(
            trust_balance='12500.50',
            date_cheque_received='2026-11-20',
            date_cheque_deposited='2026-11-22',
            balance_received_date='2026-11-23',
            balance_deposited_date='2026-11-24',
        ))
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=trust')
        self.file.refresh_from_db()
        self.assertEqual(self.file.trust_balance_cents, to_cents('12500.50'))
        self.assertEqual(str(self.file.date_cheque_received), '2026-11-20')
        self.assertEqual(str(self.file.date_cheque_deposited), '2026-11-22')
        # Balance is no longer entered by hand; it comes from the billing draft.
        self.assertIsNone(self.file.balance_cents)
        self.assertEqual(str(self.file.balance_received_date), '2026-11-23')
        self.assertEqual(str(self.file.balance_deposited_date), '2026-11-24')

        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(page, 'Preserved original records')
        self.assertContains(page, '$12,500.50 CAD')
        self.assertContains(page, '20 Nov 2026')
        self.assertContains(page, '23 Nov 2026')
        self.assertContains(page, '22 Nov 2026')
        self.assertContains(page, '24 Nov 2026')

        record_edit_page = self.client.get(f'/files/{self.file.pk}/?tab=trust&trust_edit=1')
        for field_name in (
            'trust_balance', 'date_cheque_received', 'date_cheque_deposited',
            'balance_received_date', 'balance_deposited_date',
        ):
            self.assertContains(record_edit_page, f'name="{field_name}"')
        self.assertNotContains(record_edit_page, 'name="balance"')
        self.assertContains(record_edit_page, 'Trust date cheque received')
        self.assertContains(record_edit_page, 'Trust date cheque deposited')

    def test_balance_shows_the_billing_net_balance(self):
        self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': '10000',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.file.refresh_from_db()
        self.file.trust_balance_cents = to_cents('2000')
        self.file.date_cheque_deposited = date(2026, 12, 1)
        self.file.save(update_fields=['trust_balance_cents', 'date_cheque_deposited'])

        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        # $10,000 commission + 5% GST ($500) is the expected total; the
        # $2,000 recorded trust leaves $8,500 expected.
        self.assertContains(page, '$10,500.00')
        self.assertContains(page, '$8,500.00')
        self.assertContains(page, 'not money already received')

    def test_trust_record_edit_form_layout(self):
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&trust_edit=1')
        body = page.content.decode()
        fields = [
            'name="trust_balance"',
            'name="date_cheque_received"',
            'name="date_cheque_deposited"',
            'name="balance_received_date"',
            'name="balance_deposited_date"',
        ]
        positions = [body.index(field) for field in fields]
        self.assertEqual(positions, sorted(positions))
        self.assertRegex(
            body,
            r'<div class="md:col-span-2">\s*<div class="min-w-0">\s*'
            r'<label[^>]*for="id_trust_balance"',
        )

    def test_invalid_trust_record_preserves_values_and_errors(self):
        response = self.client.post(f'/files/{self.file.pk}/trust-record/', self._record_payload(
            trust_balance='not-a-number',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="trust_balance"')
        self.assertContains(response, 'Enter a number')
        self.assertContains(response, 'value="not-a-number"')
        self.file.refresh_from_db()
        self.assertIsNone(self.file.trust_balance_cents)

    def test_general_details_update_still_saves_general_fields(self):
        response = self.client.post(f'/files/{self.file.pk}/details/', self._details_payload(
            sale_price='450000',
            expected_agent_payout='7000',
        ))
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details&edit=1')
        self.file.refresh_from_db()
        self.assertEqual(self.file.sale_price_cents, to_cents('450000'))
        self.assertEqual(self.file.expected_agent_payout_cents, to_cents('7000'))

    def test_buyer_file_hides_the_trust_deposit_record_even_with_saved_values(self):
        buyer_file = create_file(
            self.agent, '21 Buyer Ledger Street', representation='buyer',
            trust_balance_cents=to_cents('12500.50'),
            balance_cents=to_cents('4300.25'),
            date_cheque_deposited=date(2026, 11, 22),
            balance_deposited_date=date(2026, 11, 24),
        )
        page = self.client.get(f'/files/{buyer_file.pk}/?tab=details')
        self.assertNotContains(page, 'Trust deposit record')
        self.assertNotContains(page, '$12,500.50 CAD')
        self.assertNotContains(page, '$4,300.25 CAD')

    def test_agent_cannot_change_the_trust_deposit_record(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(f'/files/{self.file.pk}/trust-record/', self._record_payload(
            trust_balance='999999',
        ))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/admin-login/')
        self.file.refresh_from_db()
        self.assertIsNone(self.file.trust_balance_cents)
        self.assertIsNone(self.file.balance_cents)



class DualAgentFormTests(TestCase):
    """Dual files keep one agent per represented side."""

    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('dual.a@cbelite.ca', 'Alice', 'Alpha')
        self.agent_b = create_agent('dual.b@cbelite.ca', 'Bob', 'Beta')
        self.client.force_login(self.admin)

    def _post(self, **overrides):
        payload = file_form_payload(self.agent_a, address='40 Dual Form Road')
        payload.update(overrides)
        return self.client.post('/files/add/', payload)

    def test_buyer_and_seller_files_normalize_the_represented_side(self):
        buyer_response = self._post(representation='buyer')
        self.assertEqual(buyer_response.status_code, 302)
        buyer = TransactionFile.objects.get(address='40 Dual Form Road')
        self.assertEqual(buyer.agent, self.agent_a)
        self.assertEqual(buyer.buyer_agent, self.agent_a)
        self.assertIsNone(buyer.seller_agent)

        payload = file_form_payload(
            self.agent_b, address='41 Seller Form Road', representation='seller',
        )
        seller_response = self.client.post('/files/add/', payload)
        self.assertEqual(seller_response.status_code, 302)
        seller = TransactionFile.objects.get(address='41 Seller Form Road')
        self.assertEqual(seller.agent, self.agent_b)
        self.assertEqual(seller.seller_agent, self.agent_b)
        self.assertIsNone(seller.buyer_agent)

    def test_dual_same_agent_mirrors_both_sides(self):
        response = self._post(representation='dual', dual_agent_mode='same')
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='40 Dual Form Road')
        self.assertEqual(file.dual_agent_mode, 'same')
        self.assertEqual(file.buyer_agent, self.agent_a)
        self.assertEqual(file.seller_agent, self.agent_a)

    def test_dual_different_agents_use_each_side_picker(self):
        response = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent=self.agent_b.pk,
        )
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='40 Dual Form Road')
        self.assertEqual(file.dual_agent_mode, 'different')
        self.assertEqual(file.buyer_agent, self.agent_a)
        self.assertEqual(file.seller_agent, self.agent_b)
        self.assertEqual(file.agent, self.agent_a)

    def test_dual_different_edit_renders_side_pickers_instead_of_single_picker(self):
        file = create_file(
            self.agent_a, '43 Dual Edit Road', representation='dual',
            dual_agent_mode='different', buyer_agent=self.agent_a,
            seller_agent=self.agent_b,
        )
        html = self.client.get(f'/files/{file.pk}/edit/').content.decode()
        representation_section = html.split('data-representation-section', 1)[1].split('</section>', 1)[0]
        self.assertIn('data-agent-single hidden', representation_section)
        self.assertIn('data-agent-pair>', representation_section)

    def test_dual_different_requires_two_distinct_active_agents(self):
        missing = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent='',
        )
        self.assertEqual(missing.status_code, 200)
        self.assertContains(missing, 'Select the seller-side agent.')

        same = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent=self.agent_a.pk,
        )
        self.assertEqual(same.status_code, 200)
        self.assertContains(same, 'Choose two different agents for a Dual file')

        moved = create_agent('dual.moved@cbelite.ca', 'Moved', 'Agent', status='moved')
        inactive = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent=moved.pk,
        )
        self.assertEqual(inactive.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='40 Dual Form Road').exists())

    def test_switching_representation_clears_stale_side_agents(self):
        create = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent=self.agent_b.pk,
        )
        self.assertEqual(create.status_code, 302)
        file = TransactionFile.objects.get(address='40 Dual Form Road')

        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent_b, address=file.address, representation='buyer',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.agent, self.agent_b)
        self.assertEqual(file.buyer_agent, self.agent_b)
        self.assertIsNone(file.seller_agent)
        self.assertEqual(file.dual_agent_mode, 'same')

    def test_existing_moved_agent_remains_editable_but_new_assignments_are_active_only(self):
        moved = create_agent('dual.legacy@cbelite.ca', 'Legacy', 'Agent', status='moved')
        file = create_file(moved, '42 Legacy Agent Road')
        form = TransactionFileForm(instance=file)
        self.assertIn(moved, form.fields['agent'].queryset)

        new_form = TransactionFileForm()
        self.assertNotIn(moved, new_form.fields['agent'].queryset)
        self.assertIn(self.agent_a, new_form.fields['agent'].queryset)

    def test_posted_side_agent_cannot_be_reassigned(self):
        from agents.models import FileCapPosting

        create = self._post(
            representation='dual', dual_agent_mode='different',
            agent='', buyer_agent=self.agent_a.pk, seller_agent=self.agent_b.pk,
        )
        self.assertEqual(create.status_code, 302)
        file = TransactionFile.objects.get(address='40 Dual Form Road')
        FileCapPosting.objects.create(file=file, agent=self.agent_a, amount_cents=0)

        other = create_agent('dual.other@cbelite.ca', 'Other', 'Agent')
        blocked = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent_b, address=file.address, representation='dual',
            dual_agent_mode='different',
            buyer_agent=other.pk, seller_agent=self.agent_b.pk,
        ))
        self.assertEqual(blocked.status_code, 200)
        self.assertContains(blocked, 'The buyer side cap has already posted for Alice Alpha.')
        file.refresh_from_db()
        self.assertEqual(file.buyer_agent, self.agent_a)

        # Changing the other side is still allowed.
        allowed = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent_a, address=file.address, representation='dual',
            dual_agent_mode='different',
            buyer_agent=self.agent_a.pk, seller_agent=other.pk,
        ))
        self.assertRedirects(allowed, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.buyer_agent, self.agent_a)
        self.assertEqual(file.seller_agent, other)
