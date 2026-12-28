from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from contacts.models import Contact, FileContact
from contacts.services import crm_file_fields
from core.addresses import address_options
from core.models import AuditLog
from crm.forms import CrmContactForm
from crm.models import CrmContact
from crm.services import contact_next_follow_up
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.forms import FileConditionForm
from transactions.models import DealType, TransactionFile


class VideoSixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        DealType.objects.get_or_create(key='resale', defaults={'name': 'Resale'})
        cls.agent = create_agent('a6@example.test')
        cls.other = create_agent('b6@example.test')
        cls.admin = create_admin()
        cls.buyer = CrmContact.objects.create(
            agent=cls.agent, name='Sample Buyer', email='sample@example.test',
            address='1 Example Road, Winnipeg, MB R3X 0Z9, Canada', notes='Private memo',
        )
        cls.second = CrmContact.objects.create(agent=cls.agent, name='Second Person')
        cls.foreign = CrmContact.objects.create(agent=cls.other, name='Hidden Person')

    def setUp(self):
        self.client.force_login(self.agent.user)

    def test_notes_are_private_separate_escaped_and_append_only(self):
        url = reverse('crm_contact_note_add', args=[self.buyer.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.post(url, {'body': ' '}), 'This field is required')
        for body in ('<private>', 'Follow up soon'):
            self.assertEqual(self.client.post(url, {'body': body}).status_code, 302)
        page = self.client.get(reverse('crm_contact_detail', args=[self.buyer.pk]))
        for expected in ('Private memo', '&lt;private&gt;', 'Follow up soon'):
            self.assertContains(page, expected)
        self.assertFalse(AuditLog.objects.filter(summary__contains='Follow up soon').exists())
        self.client.force_login(self.other.user)
        self.assertEqual(self.client.post(url, {'body': 'Blocked'}).status_code, 404)
        self.client.force_login(self.admin)
        self.client.post(url, {'body': 'Blocked'})
        self.assertEqual(self.buyer.private_notes.count(), 2)

    def test_manual_date_cannot_precede_last_contact(self):
        today = timezone.localdate()
        data = dict(name='Example', classification='database', last_contacted_at=today,
                    next_follow_up_date=today - timedelta(days=1))
        form = CrmContactForm(data, agent=self.agent)
        self.assertEqual(set(form.errors), {'next_follow_up_date'})
        data['next_follow_up_date'] = today
        self.assertTrue(CrmContactForm(data, agent=self.agent).is_valid())
        self.buyer.next_follow_up_date = today - timedelta(days=1)
        self.buyer.last_contacted_at = today
        self.assertIsNone(contact_next_follow_up(self.buyer))

    def test_contact_roles_follow_draft_changes_without_touching_manual_snapshots(self):
        data = file_form_payload(self.agent, edit_contacts=1, primary_crm_contact=self.buyer.pk,
                                 additional_contacts=[self.second.pk])
        self.assertEqual(self.client.post('/my-files/add/', data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertEqual(file.file_contacts.filter(role='buyer').count(), 2)
        party = file.file_contacts.get(snapshot_email=self.buyer.email)
        self.assertEqual((party.snapshot_first_name, party.snapshot_last_name), ('Sample', 'Buyer'))
        self.assertEqual((party.snapshot_address, party.snapshot_city, party.snapshot_province,
                          party.snapshot_postal_code), ('1 Example Road', 'Winnipeg', 'MB', 'R3X 0Z9'))
        self.assertEqual(self.client.post(reverse('agent_file_edit', args=[file.pk]), data).status_code, 302)
        self.assertEqual(file.file_contacts.filter(role='buyer').count(), 2)
        manual = FileContact.objects.create(file=file, role='buyer', contact=Contact.objects.create(
            first_name='Manual'), snapshot_first_name='Original')
        data.update(representation='seller', additional_contacts=[])
        self.assertEqual(self.client.post(reverse('agent_file_edit', args=[file.pk]), data).status_code, 302)
        self.assertEqual(file.file_contacts.get(source='draft_crm').role, 'seller')
        manual.refresh_from_db()
        self.assertEqual(manual.snapshot_first_name, 'Original')
        self.client.force_login(self.admin)
        page = self.client.get(f'/files/{file.pk}/?tab=contacts')
        self.assertContains(page, 'Sample Buyer')
        self.assertNotContains(page, 'Private memo')

    def test_picker_scopes_contacts_and_keeps_edited_details_only_on_this_file(self):
        file = create_file(self.agent)
        base = f'/files/{file.pk}/contacts/'
        self.assertContains(self.client.get(base + 'picker/?q=Sample'), 'Sample Buyer')
        self.assertNotContains(self.client.get(base + 'picker/?q=Hidden'), 'Hidden Person')
        page = self.client.get(f'/my-files/{file.pk}/?tab=contacts&contact_add=1')
        self.assertContains(page, f'data-dialog-close-url="/my-files/{file.pk}/?tab=contacts"')
        self.assertNotContains(page, 'Private memo')
        original = Contact.objects.create(first_name='Existing', last_name='Name')
        self.buyer.linked_contact = original
        self.buyer.save()
        data = dict(role='lawyer_buyer', crm_source_contact=self.buyer.pk,
                    link_mode='link_crm', first_name='Updated', last_name='Name',
                    company='Example Law', city='Winnipeg', province='MB', postal_code='R3X 0Z9')
        self.assertEqual(self.client.post(base + 'add/', data).status_code, 302)
        link = file.file_contacts.get(contact=original)
        self.assertEqual(link.snapshot_first_name, 'Updated')
        self.assertEqual(link.snapshot_company, 'Example Law')
        self.assertEqual(link.snapshot_postal_code, 'R3X 0Z9')
        original.refresh_from_db()
        self.assertEqual(original.first_name, 'Existing')
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.name, 'Sample Buyer')

    def test_extension_is_not_removal(self):
        today = timezone.localdate()
        data = dict(condition_type='mortgage', deadline=today - timedelta(days=2),
                    extended_to=today + timedelta(days=3))
        form = FileConditionForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.instance.overdue)
        self.assertIsNone(form.instance.actual_removal_date)
        data['actual_removal_date'] = data['extended_to']
        self.assertEqual(set(FileConditionForm(data).errors), {'actual_removal_date'})
        data['actual_removal_date'] = today
        self.assertTrue(FileConditionForm(data).is_valid())

    def test_gypsum_is_a_suggestion_only(self):
        row = address_options('76 Gypsum Drive', [])['results'][0]
        self.assertEqual(row['postal_code'], '')
        self.assertEqual(row['possible_code'], 'R3X 0Z9')

    def test_address_from_crm_is_split_and_filled_only_for_an_exact_match(self):
        self.buyer.address = '108 North Town Rd, Winnipeg, MB, Canada'
        self.buyer.save()
        fields = crm_file_fields(self.buyer)
        self.assertEqual((fields['address'], fields['city'], fields['postal_code']),
                         ('108 North Town Road', 'Winnipeg', 'R3Y 0H2'))
        options = self.client.get('/address-suggestions/', {'q': '108 North Town'}).json()['results']
        self.assertEqual([r['address'] for r in options], ['108 North Town Road'])
        self.buyer.address = '108 North Town Road, Brandon, MB, Canada'
        self.assertEqual(crm_file_fields(self.buyer)['postal_code'], '')
        self.buyer.address = '12 Ken Oblik Drive, Winnipeg, MB, Canada'
        self.assertEqual(crm_file_fields(self.buyer)['postal_code'], '')

    def test_street_match_never_confirms_an_unknown_number_or_supplies_a_code(self):
        url = reverse('address_suggestions')
        for user in [self.agent.user, self.admin]:
            self.client.force_login(user)
            row = self.client.get(url, {'q': '423 Bridge Lake Dr'}).json()['results'][0]
            self.assertTrue(row['street_only'])
            self.assertEqual((row['address'], row['city'], row['postal_code']),
                             ('423 Bridge Lake Dr', 'Winnipeg', ''))
            self.assertNotIn('possible_code', row)
            self.assertNotIn('confirmed_code', row)
            for q in ('1-423 Bridge Lake Dr', '99999 Bridge Lake Drive', '423 Imaginary Rd'):
                self.assertEqual(self.client.get(url, {'q': q}).json()['results'], [])
            for q in ('423 Bridge Lake Dr', '76 Gyp', '108 North Town'):
                self.assertEqual(self.client.get(url, {'q': q, 'exact': '1'}).json()['results'], [])
            row = self.client.get(url, {'q': '76 Gypsum Dr', 'exact': '1'}).json()['results'][0]
            self.assertEqual((row['postal_code'], row['possible_code']), ('', 'R3X 0Z9'))
