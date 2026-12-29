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

    def test_notes_are_private_separate_and_escaped(self):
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

    def test_delete_one_private_note_or_original_note_only_on_owned_active_contact(self):
        first = self.buyer.private_notes.create(body='Private discarded note')
        keep = self.buyer.private_notes.create(body='Keep this note')
        url = reverse('crm_contact_note_delete', args=[self.buyer.pk, first.pk])
        original = reverse('crm_contact_note_delete', args=[self.buyer.pk, 0])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(reverse('crm_contact_note_delete',
                                                  args=[self.second.pk, first.pk])).status_code, 404)
        self.client.force_login(self.other.user)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.post(original).status_code, 404)
        self.client.force_login(self.admin)
        self.client.post(url)
        self.assertEqual(self.buyer.private_notes.count(), 2)
        self.client.force_login(self.agent.user)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(self.buyer.private_notes.get(), keep)
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.notes, 'Private memo')
        self.assertEqual(self.client.post(original).status_code, 302)
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.notes, '')
        self.assertFalse(AuditLog.objects.filter(summary__contains='Private discarded note').exists())
        self.buyer.voided_at = timezone.now()
        self.buyer.save(update_fields=['voided_at'])
        self.client.post(reverse('crm_contact_note_delete', args=[self.buyer.pk, keep.pk]))
        self.assertEqual(self.buyer.private_notes.get(), keep)

    def test_contact_activity_tab_logs_schedules_edits_and_preserves_errors(self):
        profile = reverse('crm_contact_detail', args=[self.buyer.pk])
        tab = profile + '?tab=activity'
        schedule = reverse('crm_contact_followup_add', args=[self.buyer.pk])
        log = reverse('crm_contact_activity_add', args=[self.buyer.pk])
        today = timezone.localdate()
        page = self.client.get(tab)
        self.assertTrue(page.context['activity_tab'])
        self.assertContains(page, 'data-open-dialog="schedule-followup"')
        data = dict(subject='Review offer', kind='call', return_to='activity', notes='Private feedback')
        invalid = self.client.post(schedule, data)
        self.assertTrue(invalid.context['activity_tab'])
        self.assertIn('due_date', invalid.context['followup_form'].errors)
        self.assertRedirects(self.client.post(schedule, dict(data, due_date=today)), tab)
        activity = self.buyer.activities.get()
        self.assertRedirects(self.client.post(log, dict(data, completed_on=today)), tab)
        edit = self.client.get(tab + f'&edit={activity.pk}')
        self.assertEqual(edit.context['edit_form'].instance.pk, activity.pk)
        self.assertRedirects(self.client.post(reverse('crm_activity_edit', args=[activity.pk]),
                             dict(data, due_date=today, crm_contact=self.buyer.pk, subject='Updated')), tab)
        self.assertContains(self.client.get(tab), 'Updated')
        self.assertEqual(self.client.get(reverse('crm_contact_detail', args=[self.second.pk])
                                         + f'?tab=activity&edit={activity.pk}').status_code, 404)

    def test_file_parties_need_no_crm_and_do_not_create_private_records_by_default(self):
        data = file_form_payload(self.agent, representation='dual', list_date='2026-10-01', list_price='525000', primary_crm_contact_role='buyer',
                                 new_additional_contacts='New Buyer', new_additional_sellers='New Seller')
        self.assertEqual(self.client.post(reverse('agent_file_create'), data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertFalse(file.primary_crm_contact_id)
        self.assertFalse(file.crm_links.exists())
        self.assertEqual(file.file_contacts.get(role='buyer').snapshot_display_name, 'New Buyer')
        self.assertEqual(file.file_contacts.get(role='seller').snapshot_display_name, 'New Seller')
        self.assertFalse(CrmContact.objects.filter(agent=self.agent, name__startswith='New').exists())
        add = reverse('file_contact_add', args=[file.pk])
        self.assertEqual(self.client.post(add, {'role': 'buyer', 'link_mode': 'new',
                                              'first_name': 'Another', 'last_name': 'Buyer'}).status_code, 302)
        self.assertTrue(file.file_contacts.filter(snapshot_first_name='Another').exists())
        self.assertFalse(CrmContact.objects.filter(agent=self.agent, name='Another Buyer').exists())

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
        data.update(representation='seller', list_date='2026-10-01', list_price='525000', additional_contacts=[])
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
