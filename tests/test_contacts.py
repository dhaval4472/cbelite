from django.test import TestCase

from contacts.models import Contact, FileContact
from core.models import AuditLog
from contacts.services import sync_assigned_agent_contact
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file, file_form_payload,
)
from transactions.models import TransactionFile


class ContactWorkflowTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('contacts@cbelite.ca')
        self.file_a = create_file(self.agent, '310 Contact Lane')
        self.file_b = create_file(self.agent, '311 Contact Lane')
        self.client.force_login(self.admin)

    def _add_saved(self, file, contact, role, **changes):
        details = {field: getattr(contact, field) for field in (
            'first_name', 'last_name', 'company', 'address', 'city', 'country',
            'province', 'postal_code', 'phone', 'mobile', 'email',
        )}
        data = contact_form_payload(**details, source_contact=contact.pk, role=role)
        data.update(changes)
        return self.client.post(f'/files/{file.pk}/contacts/add/', data)

    def test_saved_contact_prefill_creates_new_contacts_with_independent_roles(self):
        source = Contact.objects.create(
            first_name='Margaret', last_name='Halloway',
            company='Halloway Legal', email='margaret@example.test', city='Winnipeg',
        )
        self.assertRedirects(
            self._add_saved(self.file_a, source, 'buyer'),
            f'/files/{self.file_a.pk}/?tab=contacts',
        )
        self.assertRedirects(
            self._add_saved(self.file_b, source, 'lawyer_seller'),
            f'/files/{self.file_b.pk}/?tab=contacts',
        )
        # The selected saved contact is only a prefill source; each save creates
        # a new reusable contact from the submitted details.
        self.assertEqual(Contact.objects.count(), 3)
        source.refresh_from_db()
        self.assertEqual(source.first_name, 'Margaret')
        links = FileContact.objects.order_by('pk')
        self.assertEqual([link.role for link in links], ['buyer', 'lawyer_seller'])
        self.assertEqual([link.snapshot_company for link in links],
                         ['Halloway Legal', 'Halloway Legal'])
        self.assertNotIn(source.pk, [link.contact_id for link in links])

    def test_new_company_only_contact_is_valid_and_reusable(self):
        data = contact_form_payload(
            company='Northstar Realty', email='office@example.test',
            city='Winnipeg', role='opposite_brokerage',
        )
        response = self.client.post(f'/files/{self.file_a.pk}/contacts/add/', data)
        self.assertRedirects(response, f'/files/{self.file_a.pk}/?tab=contacts')
        contact = Contact.objects.get(company='Northstar Realty')
        link = FileContact.objects.get(file=self.file_a, contact=contact)
        self.assertEqual(link.role, 'opposite_brokerage')
        self.assertEqual(link.snapshot_display_name, 'Northstar Realty')
        self.assertEqual(contact.first_name, '')

    def test_saved_details_edits_create_new_contacts_without_touching_source(self):
        source = Contact.objects.create(
            first_name='Priya', last_name='Sharma', city='Winnipeg',
            email='priya@example.test',
        )
        self.assertRedirects(
            self._add_saved(self.file_a, source, 'buyer', city='Brandon'),
            f'/files/{self.file_a.pk}/?tab=contacts',
        )
        self.assertRedirects(
            self._add_saved(self.file_b, source, 'lawyer_buyer'),
            f'/files/{self.file_b.pk}/?tab=contacts',
        )
        source.refresh_from_db()
        link_a = FileContact.objects.get(file=self.file_a)
        link_b = FileContact.objects.get(file=self.file_b)
        self.assertEqual(Contact.objects.count(), 3)
        self.assertEqual(source.city, 'Winnipeg')
        self.assertEqual(link_a.role, 'buyer')
        self.assertEqual(link_a.snapshot_city, 'Brandon')
        self.assertEqual(link_a.contact.city, 'Brandon')
        self.assertEqual(link_b.role, 'lawyer_buyer')
        self.assertEqual(link_b.snapshot_city, 'Winnipeg')
        self.assertEqual(link_b.contact.city, 'Winnipeg')

    def test_admin_can_add_multiple_new_contacts(self):
        first = contact_form_payload(first_name='Amy', last_name='Cheng', role='seller')
        first['add_another'] = '1'
        self.assertRedirects(
            self.client.post(f'/files/{self.file_a.pk}/contacts/add/', first),
            f'/files/{self.file_a.pk}/contacts/add/',
        )
        second = contact_form_payload(company='Cedar Law', role='lawyer_seller')
        self.assertRedirects(
            self.client.post(f'/files/{self.file_a.pk}/contacts/add/', second),
            f'/files/{self.file_a.pk}/?tab=contacts',
        )
        self.assertEqual(Contact.objects.count(), 2)
        self.assertEqual(
            set(FileContact.objects.filter(file=self.file_a).values_list('role', flat=True)),
            {'seller', 'lawyer_seller'},
        )

    def test_new_contact_without_name_or_company_is_rejected(self):
        response = self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(role='buyer', email='nobody@example.test'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter at least a name or a company for this contact.')
        self.assertFalse(Contact.objects.exists())

    def test_add_page_has_one_form_and_prefill_details(self):
        Contact.objects.create(first_name='Lena', last_name='Ford', company='Ford Legal')
        page = self.client.get(f'/files/{self.file_a.pk}/contacts/add/')
        self.assertContains(page, 'data-contact-source')
        self.assertContains(page, 'data-first-name="Lena"')
        self.assertNotContains(page, 'Create a New Contact')
        self.assertNotContains(page, 'data-mode-button')

    def test_picker_searches_by_name_company_and_email(self):
        Contact.objects.create(first_name='Sandra', last_name='Stone', company='Stone Law')
        Contact.objects.create(first_name='Marta', last_name='Moss', company='Moss Realty',
                               email='marta@example.test')
        for query in ('Sandra', 'Stone Law', 'marta@example.test'):
            with self.subTest(query=query):
                response = self.client.get(
                    f'/files/{self.file_a.pk}/contacts/picker/?q={query}',
                    headers={'HX-Request': 'true'},
                )
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'contacts/partials/contact_picker.html')

        response = self.client.get(f'/files/{self.file_a.pk}/contacts/picker/?q=Sandra')
        self.assertContains(response, 'Sandra Stone')
        self.assertNotContains(response, 'Moss Realty')

    def test_edit_this_file_only_preserves_other_snapshots_and_address_book(self):
        contact = Contact.objects.create(
            first_name='Elaine', last_name='Dubois', city='Winnipeg',
        )
        self._add_saved(self.file_a, contact, 'seller')
        self._add_saved(self.file_b, contact, 'buyer')
        link_a = FileContact.objects.get(file=self.file_a)
        link_b = FileContact.objects.get(file=self.file_b)
        created_contact = link_a.contact

        response = self.client.post(f'/files/{self.file_a.pk}/contacts/{link_a.pk}/edit/', {
            'role': 'dual', 'scope': 'this_file',
            **contact_form_payload(first_name='Elaine', last_name='Dubois', city='Brandon'),
        })
        self.assertRedirects(response, f'/files/{self.file_a.pk}/?tab=contacts')
        link_a.refresh_from_db()
        link_b.refresh_from_db()
        created_contact.refresh_from_db()
        self.assertEqual(link_a.snapshot_city, 'Brandon')
        self.assertEqual(link_a.role, 'dual')
        self.assertEqual(link_b.snapshot_city, 'Winnipeg')
        self.assertEqual(created_contact.city, 'Winnipeg')

    def test_edit_address_book_updates_contact_but_not_other_file_snapshots(self):
        contact = Contact.objects.create(
            first_name='Samuel', last_name='Okoye', city='Winnipeg',
        )
        self._add_saved(self.file_a, contact, 'seller')
        self._add_saved(self.file_b, contact, 'buyer')
        link_a = FileContact.objects.get(file=self.file_a)
        link_b = FileContact.objects.get(file=self.file_b)
        created_contact = link_a.contact

        self.client.post(f'/files/{self.file_a.pk}/contacts/{link_a.pk}/edit/', {
            'role': 'seller', 'scope': 'address_book',
            **contact_form_payload(first_name='Samuel', last_name='Okoye', city='Selkirk'),
        })
        created_contact.refresh_from_db()
        link_a.refresh_from_db()
        link_b.refresh_from_db()
        self.assertEqual(created_contact.city, 'Selkirk')
        self.assertEqual(link_a.snapshot_city, 'Selkirk')
        self.assertEqual(link_b.snapshot_city, 'Winnipeg')
        contact.refresh_from_db()
        self.assertEqual(contact.city, 'Winnipeg')

    def test_invalid_shared_contact_form_is_rejected_without_changes(self):
        contact = Contact.objects.create(first_name='Cynthia', last_name='Reyes')
        self._add_saved(self.file_a, contact, 'seller')
        link = FileContact.objects.get(file=self.file_a)
        response = self.client.post(f'/files/{self.file_a.pk}/contacts/{link.pk}/edit/', {
            'role': 'seller', 'scope': 'this_file',
            **contact_form_payload(first_name='', last_name='', company=''),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter at least a name or a company for this contact.')
        link.refresh_from_db()
        self.assertEqual(link.snapshot_first_name, 'Cynthia')

    def test_agent_can_add_contact_to_assigned_file_but_search_is_scoped(self):
        visible = Contact.objects.create(
            first_name='Visible', last_name='Match', company='Match Realty',
        )
        link = FileContact(file=self.file_a, contact=visible, role='buyer')
        link.apply_snapshot()
        link.save()
        hidden = Contact.objects.create(
            first_name='Global', last_name='Private', company='Private Realty',
        )
        other_agent = create_agent('other.contact@cbelite.ca', 'Other', 'Agent')
        other_file = create_file(other_agent, '900 Other Contact Road')
        other_contact = Contact.objects.create(
            first_name='OtherFile', last_name='Hidden',
        )
        other_link = FileContact(file=other_file, contact=other_contact, role='buyer')
        other_link.apply_snapshot()
        other_link.save()

        self.client.force_login(self.agent.user)
        add_page = self.client.get(f'/files/{self.file_a.pk}/contacts/add/')
        self.assertEqual(add_page.status_code, 200)
        self.assertContains(add_page, 'Search saved contacts')
        self.assertContains(add_page, 'data-contact-picker')
        picker = self.client.get(f'/files/{self.file_a.pk}/contacts/picker/?q=Match')
        self.assertContains(picker, 'Visible Match')
        self.assertNotContains(picker, 'Global Private')
        self.assertNotContains(picker, 'OtherFile Hidden')
        self.assertNotContains(
            self.client.get(f'/files/{self.file_a.pk}/contacts/picker/?q=Private'), 'Global Private',
        )

        response = self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(first_name='AgentAdded', last_name='Client', role='buyer'),
        )
        self.assertRedirects(response, f'/my-files/{self.file_a.pk}/?tab=contacts')
        added = Contact.objects.get(first_name='AgentAdded', last_name='Client')
        self.assertTrue(FileContact.objects.filter(
            file=self.file_a, contact=added, role='buyer',
        ).exists())
        self.assertTrue(AuditLog.objects.filter(
            actor=self.agent.user, action='Contact added to file',
        ).exists())

        denied = self.client.post(
            f'/files/{other_file.pk}/contacts/add/',
            contact_form_payload(first_name='Denied', last_name='Contact', role='buyer'),
        )
        self.assertEqual(denied.status_code, 404)
        self.assertFalse(Contact.objects.filter(first_name='Denied').exists())
        hidden.refresh_from_db()

    def test_agent_can_link_existing_scoped_contact_without_creating_duplicate(self):
        existing = Contact.objects.create(
            first_name='Reuse', last_name='Me', company='Reuse Realty',
            email='reuse@example.test',
        )
        link = FileContact(file=self.file_a, contact=existing, role='seller')
        link.apply_snapshot()
        link.save()
        other_agent = create_agent('unassigned.link@cbelite.ca', 'Unassigned', 'Agent')
        other_file = create_file(other_agent, '901 Unassigned Link Road')
        foreign = Contact.objects.create(
            first_name='Foreign', last_name='Contact',
        )
        foreign_link = FileContact(file=other_file, contact=foreign, role='buyer')
        foreign_link.apply_snapshot()
        foreign_link.save()

        self.client.force_login(self.agent.user)
        before = Contact.objects.count()
        response = self.client.post(f'/files/{self.file_b.pk}/contacts/add/', {
            'role': 'buyer',
            'source_contact': existing.pk,
            'link_mode': 'link',
        })
        self.assertRedirects(response, f'/my-files/{self.file_b.pk}/?tab=contacts')
        self.assertEqual(Contact.objects.count(), before)
        new_link = FileContact.objects.get(file=self.file_b, contact=existing)
        self.assertEqual(new_link.role, 'buyer')
        self.assertEqual(new_link.snapshot_display_name, 'Reuse Me')

        # A contact that only exists on another agent's file cannot be linked.
        response = self.client.post(f'/files/{self.file_b.pk}/contacts/add/', {
            'role': 'buyer', 'source_contact': foreign.pk, 'link_mode': 'link',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FileContact.objects.filter(
            file=self.file_b, contact=foreign,
        ).count(), 0)

    def test_agent_cannot_edit_existing_contacts_or_use_global_directory(self):
        self.client.force_login(self.agent.user)
        contact = Contact.objects.create(first_name='Existing', last_name='Contact')
        link = FileContact(file=self.file_a, contact=contact, role='buyer')
        link.apply_snapshot()
        link.save()
        response = self.client.get(
            f'/files/{self.file_a.pk}/contacts/{link.pk}/edit/',
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertIn(self.client.get('/contacts/').status_code, (302, 404))

    def test_agent_sees_only_contacts_on_assigned_file(self):
        contact_a = Contact.objects.create(first_name='Visible', last_name='Contact')
        contact_b = Contact.objects.create(first_name='Hidden', last_name='Contact')
        self._add_saved(self.file_a, contact_a, 'buyer')
        self.client.force_login(self.agent.user)
        page = self.client.get(f'/my-files/{self.file_a.pk}/?tab=contacts')
        self.assertContains(page, 'Visible Contact')
        self.assertNotContains(page, 'Hidden Contact')

    def test_admin_file_pages_show_edit_contact_link_but_agent_pages_do_not(self):
        contact = Contact.objects.create(first_name='Editable', last_name='Contact')
        self._add_saved(self.file_a, contact, 'buyer')
        link = FileContact.objects.get(file=self.file_a)
        urls = (f'/files/{self.file_a.pk}/', f'/files/{self.file_a.pk}/?tab=contacts')
        edit_url = f'/files/{self.file_a.pk}/contacts/{link.pk}/edit/'
        for url in urls:
            with self.subTest(url=url, role='admin'):
                page = self.client.get(url)
                self.assertContains(page, edit_url)
                self.assertContains(page, 'Edit Contact')
        self.client.force_login(self.agent.user)
        for url in (
            f'/my-files/{self.file_a.pk}/',
            f'/my-files/{self.file_a.pk}/?tab=contacts',
        ):
            with self.subTest(url=url, role='agent'):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertNotContains(page, edit_url)
                self.assertNotContains(page, 'Edit Contact')

    def test_opposite_brokerage_requires_brokerage_name(self):
        response = self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(first_name='Pat', last_name='Smith', role='opposite_brokerage'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the brokerage name')
        self.assertContains(response, 'Brokerage Name')
        html = response.content.decode()
        self.assertLess(html.index('name="company"'), html.index('name="first_name"'))
        self.assertFalse(Contact.objects.exists())

    def test_opposite_brokerage_edit_shows_brokerage_name_first_and_requires_it(self):
        self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(company='Opposite Realty', role='opposite_brokerage'),
        )
        link = FileContact.objects.get(file=self.file_a)
        page = self.client.get(f'/files/{self.file_a.pk}/contacts/{link.pk}/edit/')
        self.assertContains(page, 'data-contact-role-select')
        self.assertContains(page, 'Brokerage Name')
        html = page.content.decode()
        self.assertLess(html.index('name="company"'), html.index('name="first_name"'))

        response = self.client.post(
            f'/files/{self.file_a.pk}/contacts/{link.pk}/edit/',
            {'role': 'opposite_brokerage', 'scope': 'this_file',
             **contact_form_payload(first_name='Pat', last_name='Smith')},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the brokerage name')
        link.refresh_from_db()
        self.assertEqual(link.snapshot_company, 'Opposite Realty')

    def test_builder_role_is_available(self):
        response = self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(company='Builder Co', role='builder'),
        )
        self.assertRedirects(response, f'/files/{self.file_a.pk}/?tab=contacts')
        link = FileContact.objects.get(file=self.file_a)
        self.assertEqual(link.role, 'builder')
        page = self.client.get(f'/files/{self.file_a.pk}/?tab=contacts')
        self.assertContains(page, 'Builder')
        self.assertNotContains(page, 'Reusable')

    def test_multiple_buyers_and_sellers_are_numbered_on_the_file(self):
        for index, role in enumerate(('buyer', 'buyer', 'seller', 'seller')):
            self.client.post(
                f'/files/{self.file_a.pk}/contacts/add/',
                contact_form_payload(first_name=f'Person {index}', role=role),
            )
        page = self.client.get(f'/files/{self.file_a.pk}/?tab=contacts')
        for label in ('Buyer — 1', 'Buyer — 2', 'Seller — 1', 'Seller — 2'):
            self.assertContains(page, label)
        self.assertEqual(FileContact.objects.filter(file=self.file_a, role='buyer').count(), 2)
        self.assertEqual(FileContact.objects.filter(file=self.file_a, role='seller').count(), 2)

    def test_opposite_brokerage_gets_its_own_colour_badge(self):
        self.client.post(
            f'/files/{self.file_a.pk}/contacts/add/',
            contact_form_payload(company='Opposite Realty', role='opposite_brokerage'),
        )
        page = self.client.get(f'/files/{self.file_a.pk}/?tab=contacts')
        self.assertContains(page, 'badge-brokerage')
        self.assertNotContains(page, 'badge-neutral')


class AssignedAgentContactTests(TestCase):
    """The assigned agent is attached automatically with the file's role."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'auto.agent@cbelite.ca', 'Auto', 'Agent',
            cell_phone='(204) 555-0177', address='77 Brokerage Road',
            postal_code='R3C 4T2',
        )
        self.client.force_login(self.admin)

    def _create_file(self, address, representation='buyer', agent=None):
        agent = agent or self.agent
        response = self.client.post('/files/add/', file_form_payload(
            agent, address=address, representation=representation,
        ))
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(address=address)

    def test_buyer_seller_and_dual_map_to_one_auto_contact_each(self):
        cases = [
            ('10 Auto Buyer Lane', 'buyer', 'office_buyer', 'Office Buyer Side'),
            ('11 Auto Seller Lane', 'seller', 'office_seller', 'Office Seller Side'),
            ('12 Auto Dual Lane', 'dual', 'dual', 'Dual'),
        ]
        for address, representation, expected_role, expected_display in cases:
            with self.subTest(representation=representation):
                file = self._create_file(address, representation)
                links = FileContact.objects.filter(file=file)
                self.assertEqual(links.count(), 1)
                link = links.get()
                self.assertEqual(link.source, 'assigned_agent')
                self.assertEqual(link.role, expected_role)
                self.assertEqual(link.get_role_display(), expected_display)

    def test_auto_contact_copies_agent_and_cb_elite_details(self):
        file = self._create_file('13 Auto Details Lane', 'dual')
        link = FileContact.objects.get(file=file)
        self.assertEqual(link.snapshot_first_name, 'Auto')
        self.assertEqual(link.snapshot_last_name, 'Agent')
        self.assertEqual(link.snapshot_email, 'auto.agent@cbelite.ca')
        self.assertEqual(link.snapshot_company, 'CB Elite')
        self.assertEqual(link.snapshot_address, '77 Brokerage Road')
        self.assertEqual(link.snapshot_city, 'Winnipeg')
        self.assertEqual(link.snapshot_province, 'Manitoba')
        self.assertEqual(link.snapshot_country, 'Canada')
        self.assertEqual(link.snapshot_postal_code, 'R3C 4T2')
        self.assertEqual(link.snapshot_phone, '(204) 555-0177')

    def test_same_agent_contact_is_reused_across_files(self):
        first = self._create_file('14 Auto Reuse One', 'buyer')
        second = self._create_file('15 Auto Reuse Two', 'seller')
        self.assertEqual(Contact.objects.filter(email='auto.agent@cbelite.ca').count(), 1)
        first_contact = FileContact.objects.get(file=first).contact
        second_contact = FileContact.objects.get(file=second).contact
        self.assertEqual(first_contact.pk, second_contact.pk)

    def test_representation_change_updates_only_the_auto_contact_role(self):
        file = self._create_file('16 Auto Role Lane', 'buyer')
        self.client.post(
            f'/files/{file.pk}/contacts/add/',
            contact_form_payload(first_name='Manual', last_name='Buyer', role='buyer'),
        )
        manual = FileContact.objects.get(file=file, source='manual')

        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent, address=file.address, representation='dual',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')

        auto = FileContact.objects.get(file=file, source='assigned_agent')
        manual.refresh_from_db()
        self.assertEqual(auto.role, 'dual')
        self.assertEqual(manual.role, 'buyer')
        self.assertEqual(FileContact.objects.filter(file=file).count(), 2)

    def test_assigned_agent_change_switches_the_auto_contact(self):
        other = create_agent(
            'replacement.agent@cbelite.ca', 'Replace', 'Agent',
            cell_phone='(204) 555-0188', address='88 New Brokerage Road',
            postal_code='R3C 5T3',
        )
        file = self._create_file('17 Auto Swap Lane', 'buyer')
        original = FileContact.objects.get(file=file, source='assigned_agent').contact

        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            other, address=file.address, representation='seller',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')

        link = FileContact.objects.get(file=file, source='assigned_agent')
        self.assertNotEqual(link.contact_id, original.pk)
        self.assertEqual(link.contact.email, 'replacement.agent@cbelite.ca')
        self.assertEqual(link.role, 'office_seller')
        self.assertEqual(link.snapshot_last_name, 'Agent')
        self.assertEqual(link.snapshot_address, '88 New Brokerage Road')
        self.assertEqual(link.snapshot_postal_code, 'R3C 5T3')
        self.assertEqual(FileContact.objects.filter(file=file).count(), 1)

    def test_existing_manual_link_to_the_agent_contact_is_adopted(self):
        file = create_file(self.agent, '18 Auto Adopt Lane', representation='buyer')
        contact = Contact.objects.create(
            first_name='Auto', last_name='Agent', email='auto.agent@cbelite.ca',
            company='CB Elite', city='Winnipeg',
        )
        link = FileContact(file=file, contact=contact, role='seller', source='manual')
        link.apply_snapshot(contact)
        link.save()

        sync_assigned_agent_contact(file, actor=self.admin)

        self.assertEqual(FileContact.objects.filter(file=file).count(), 1)
        link.refresh_from_db()
        self.assertEqual(link.source, 'assigned_agent')
        self.assertEqual(link.role, 'office_buyer')

    def test_auto_contact_is_marked_and_uses_office_side_label(self):
        file = self._create_file('19 Auto Marker Lane', 'buyer')
        page = self.client.get(f'/files/{file.pk}/?tab=contacts')
        self.assertContains(page, 'Assigned agent')
        self.assertContains(page, 'Office Buyer Side')

    def test_manual_contact_form_does_not_offer_office_roles(self):
        file = self._create_file('20 Manual Roles Lane', 'buyer')
        page = self.client.get(f'/files/{file.pk}/contacts/add/')
        self.assertNotContains(page, 'Office Buyer Side')
        self.assertNotContains(page, 'Office Seller Side')


class DualAgentContactTests(TestCase):
    """Dual files with different agents get one auto contact per agent."""

    def setUp(self):
        self.admin = create_admin()
        self.buyer_agent = create_agent('dual.contact.buyer@cbelite.ca', 'Bea', 'Buyer')
        self.seller_agent = create_agent('dual.contact.seller@cbelite.ca', 'Sam', 'Seller')
        self.other_agent = create_agent('dual.contact.other@cbelite.ca', 'Ola', 'Other')
        self.client.force_login(self.admin)

    def _create_dual_file(self, address='70 Dual Contact Road', buyer=None, seller=None):
        payload = file_form_payload(
            buyer or self.buyer_agent, address=address, representation='dual',
            dual_agent_mode='different',
            buyer_agent=(buyer or self.buyer_agent).pk,
            seller_agent=(seller or self.seller_agent).pk,
        )
        payload['agent'] = ''
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(address=address)

    def test_dual_different_creates_buyer_and_seller_auto_contacts(self):
        file = self._create_dual_file()
        links = FileContact.objects.filter(file=file, source='assigned_agent').order_by('role')
        self.assertEqual(links.count(), 2)
        buyer_link, seller_link = links
        self.assertEqual(buyer_link.role, 'office_buyer')
        self.assertEqual(buyer_link.auto_agent, self.buyer_agent)
        self.assertEqual(buyer_link.snapshot_email, 'dual.contact.buyer@cbelite.ca')
        self.assertEqual(seller_link.role, 'office_seller')
        self.assertEqual(seller_link.auto_agent, self.seller_agent)
        self.assertEqual(seller_link.snapshot_email, 'dual.contact.seller@cbelite.ca')

    def test_switching_to_same_agent_removes_redundant_auto_link_but_keeps_manual(self):
        file = self._create_dual_file()
        self.client.post(
            f'/files/{file.pk}/contacts/add/',
            contact_form_payload(first_name='Manual', last_name='Buyer', role='buyer'),
        )
        manual = FileContact.objects.get(file=file, source='manual')

        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.buyer_agent, address=file.address, representation='dual',
            dual_agent_mode='same',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')

        auto_links = FileContact.objects.filter(file=file, source='assigned_agent')
        self.assertEqual(auto_links.count(), 1)
        auto = auto_links.get()
        self.assertEqual(auto.role, 'dual')
        self.assertEqual(auto.auto_agent, self.buyer_agent)
        manual.refresh_from_db()
        self.assertEqual(manual.role, 'buyer')
        self.assertEqual(FileContact.objects.filter(file=file).count(), 2)

    def test_changing_one_side_agent_updates_only_that_auto_link(self):
        file = self._create_dual_file()
        buyer_link = FileContact.objects.get(
            file=file, source='assigned_agent', auto_agent=self.buyer_agent,
        )
        seller_link = FileContact.objects.get(
            file=file, source='assigned_agent', auto_agent=self.seller_agent,
        )

        payload = file_form_payload(
            self.buyer_agent, address=file.address, representation='dual',
            dual_agent_mode='different',
            buyer_agent=self.buyer_agent.pk, seller_agent=self.other_agent.pk,
        )
        payload['agent'] = ''
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')

        buyer_link.refresh_from_db()
        self.assertEqual(buyer_link.auto_agent, self.buyer_agent)
        self.assertEqual(buyer_link.contact.email, 'dual.contact.buyer@cbelite.ca')
        new_seller_link = FileContact.objects.get(
            file=file, source='assigned_agent', auto_agent=self.other_agent,
        )
        self.assertEqual(new_seller_link.role, 'office_seller')
        self.assertEqual(new_seller_link.contact.email, 'dual.contact.other@cbelite.ca')
        self.assertFalse(FileContact.objects.filter(pk=seller_link.pk).exists())
        self.assertEqual(
            FileContact.objects.filter(file=file, source='assigned_agent').count(), 2,
        )
