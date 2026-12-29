from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from agents.models import FileCapPosting
from agents.reminders import agent_action_items, month_events
from billing.services import billing_preview_sides, office_breakdown_summary
from crm.models import CrmContact, OpenHouseEvent
from tests.helpers import create_admin, create_agent, create_file, file_form_payload, make_policies
from transactions.forms import ReviewFinalizeForm
from transactions.models import DealType, TransactionFile
from transactions.services import file_calendar_date_events


class VideoFourTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        DealType.objects.get_or_create(key='resale', defaults={'name': 'Resale'})
        self.agent = create_agent('host@example.test')
        self.client.force_login(self.agent.user)

    def test_visitor_flow_consent_and_privacy(self):
        url = reverse('crm_open_house_list')
        self.assertContains(self.client.get(url), 'Create sign-in form')
        data = dict(property_address='123 Visitor Way', event_date=self.today,
                    start_time='14:00', end_time='13:00')
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertFalse(OpenHouseEvent.objects.exists())
        data['end_time'] = '16:00'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        event = OpenHouseEvent.objects.get()
        url = reverse('crm_visitor_sign_in', args=[event.pk])
        guest = dict(name='Visitor One', phone='2045550100', email='guest@example.test')
        self.assertEqual(self.client.post(url, dict(guest, represented='no')).status_code, 200)
        self.assertEqual(event.visitors.count(), 0)
        for represented, listings in [('yes', 'yes'), ('no', 'no'), ('no', 'yes')]:
            response = self.client.post(url, dict(guest, represented=represented, listings=listings), follow=True)
            self.assertContains(response, 'Thank you')
            self.assertNotContains(response, guest['name'])
            self.assertEqual(CrmContact.objects.count(), int(represented == 'no' and listings == 'yes'))
        contact = CrmContact.objects.get()
        self.assertEqual((contact.agent, contact.classification, contact.source, contact.database_level),
                         (self.agent, 'database', 'open_house', ''))
        self.assertIsNone(event.visitors.get(represented=True).wants_listings)
        detail = reverse('crm_open_house_event', args=[event.pk])
        page = self.client.get(detail)
        self.assertEqual([len(group) for _, group in page.context['groups']], [1, 2])
        self.client.force_login(create_agent('other@example.test').user)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_repeat_business_and_scoped_file_selection(self):
        contact = CrmContact.objects.create(agent=self.agent, name='Repeat Buyer', classification='database')
        old = create_file(self.agent, primary_crm_contact=contact, primary_crm_contact_role='buyer',
                          billing_pushed_on=self.today)
        new = create_file(self.agent, representation='seller', billing_pushed_on=self.today)
        other = create_file(create_agent('unrelated@example.test'), address='Hidden Street')
        response = self.client.post(reverse('crm_contact_status', args=[contact.pk]),
                                    {'classification': 'lead'}, follow=True)
        self.assertContains(response, 'New deal with')
        self.assertContains(response, 'data-linked="buyer"')
        self.assertNotContains(response, other.address)
        self.assertContains(response, 'id="log-activity"')
        link = reverse('crm_contact_link_file', args=[contact.pk])
        self.assertEqual(self.client.post(link, {'file': other.pk}).status_code, 404)
        for file in [old, new, new]:
            self.client.post(link, {'file': file.pk, 'role': 'buyer'})
        self.assertEqual(contact.file_links.get().role, 'seller')
        page = self.client.get(reverse('crm_contact_detail', args=[contact.pk]))
        self.assertCountEqual([row.contact_role for row in page.context['files']], ['buyer', 'seller'])
        self.assertEqual(self.client.get(reverse('crm_home')).context['closed_year_count'], 2)
        self.assertEqual(len(self.client.get('/my-files/?closed_year=1').context['files']), 2)
        page = self.client.get('/my-files/add/', dict(crm_contact=contact.pk, previous=old.pk, representation='seller'))
        self.assertEqual(page.context['form']['address'].value(), old.address)
        self.assertEqual(page.context['form']['representation'].value(), 'seller')

    def test_save_first_extend_and_complete_then_submit(self):
        now = self.today
        person = CrmContact.objects.create(agent=self.agent, name='First')
        second = CrmContact.objects.create(agent=self.agent, name='Second')
        page = self.client.get('/my-files/add/')
        self.assertNotContains(page, 'name="conditions_status"')
        self.assertNotContains(page, 'value="submit_review"')
        self.assertContains(page, 'name="acceptance_date"')
        data = file_form_payload(self.agent, action='submit_review', offer_date='', possession_date='',
                                 primary_crm_contact=person.pk, primary_crm_contact_role='seller',
                                 edit_contacts=1, additional_contacts=[second.pk])
        data.update({'conditions-TOTAL_FORMS': 1, 'conditions-INITIAL_FORMS': 0,
                     'conditions-0-condition_type': 'mortgage',
                     'conditions-0-deadline': now - timedelta(days=2)})
        self.assertEqual(self.client.post('/my-files/add/', data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertEqual(file.review_status, 'draft')
        self.assertEqual(file.conditions_status, 'yes')
        self.assertEqual(file.primary_crm_contact_role, 'buyer')
        self.assertEqual(file.crm_links.get().role, 'buyer')
        condition = file.conditions.get()
        self.assertTrue(condition.overdue)
        self.assertContains(self.client.get('/my-files/'), 'overdue')
        submit = reverse('agent_file_submit', args=[file.pk])
        page = self.client.post(submit, follow=True)
        self.assertEqual(len(page.context['missing_review_dates']), 4)
        self.assertContains(page, 'Add dates before submitting')
        self.assertNotContains(page, 'All conditions removed.')
        data.update({'action': 'save', 'offer_date': now, 'acceptance_date': now,
                     'possession_date': now, 'conditions-INITIAL_FORMS': 1, 'conditions-0-id': condition.pk,
                     'conditions-0-extended_to': now, 'conditions-0-notes': 'Agreed extension'})
        edit = reverse('agent_file_edit', args=[file.pk])
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.trust_profile.acceptance_date, now)
        self.assertEqual(file.conditions.get().effective_deadline, now)
        self.assertTrue(any(item.get('condition_id') == condition.pk for item in agent_action_items(self.agent)))
        self.assertEqual(len([item for item in month_events(self.agent.user) if file.address in item['title']]), 2)
        self.assertContains(self.client.get(reverse('calendar_events')), file.address)
        self.assertTrue(any(item['event_date'] == now and item['source_type'] == 'file_condition'
                            for item in file_calendar_date_events(file)))
        self.assertEqual(len(self.client.post(submit, follow=True).context['missing_review_dates']), 1)
        data.update({'acceptance_date': '', 'action': 'save'})
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        data.update({'conditions-0-actual_removal_date': now, 'acceptance_date': now, 'action': 'submit_review'})
        self.assertRedirects(self.client.post(edit, data), reverse('agent_file_detail', args=[file.pk]))
        self.assertFalse(any(item.get('condition_id') == condition.pk for item in agent_action_items(self.agent)))
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.client.force_login(create_admin())
        page = self.client.get(file.get_absolute_url())
        self.assertContains(page, 'Agent chat')
        self.assertContains(page, 'All conditions removed.')
        finalize = reverse('file_review_finalize', args=[file.pk])
        review = self.client.get(finalize)
        self.assertNotContains(review, 'Please correct the office review fields')
        self.assertContains(review, 'Percentage of sale price')
        result = self.client.post(finalize, dict(file_number='VID4', sale_price='420000',
                                        expected_agent_payout='2', estimate_mode='percent',
                                        multiple_offers='yes'))
        self.assertEqual(result.status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.expected_agent_payout_cents, 840000)
        self.assertEqual(file.multiple_offers, 'yes')
        self.assertFalse(file.agent_payouts.exists())

    def test_dual_contacts_and_reject_foreign_agent(self):
        seller = CrmContact.objects.create(agent=self.agent, name='Seller')
        buyer = CrmContact.objects.create(agent=self.agent, name='Buyer')
        foreign = CrmContact.objects.create(agent=create_agent('other@example.test'), name='Private')
        data = file_form_payload(self.agent, representation='dual', list_date='2026-10-01', list_price='525000', edit_contacts=1,
                                 additional_contacts=[buyer.pk], additional_sellers=[foreign.pk])
        page = self.client.post('/my-files/add/', data)
        self.assertIn('additional_sellers', page.context['form'].errors)
        self.assertFalse(TransactionFile.objects.exists())
        data['additional_sellers'] = [seller.pk]
        self.assertEqual(self.client.post('/my-files/add/', data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertEqual(dict(file.crm_links.values_list('contact_id', 'role')),
                         {seller.pk: 'seller', buyer.pk: 'buyer'})

    def test_estimate_and_no_default_multiple_offers(self):
        file = create_file(self.agent, multiple_offers='')
        for mode, value, expected in [('percent', '2', 840000), ('fixed', '8000', 800000)]:
            form = ReviewFinalizeForm(dict(sale_price='420000', estimate_mode=mode,
                                           expected_agent_payout=value), instance=file)
            self.assertTrue(form.is_valid(), form.errors)
            draft = form.save(commit=False)
            self.assertEqual(draft.expected_agent_payout_cents, expected)
            self.assertEqual(draft.multiple_offers, '')
            self.assertEqual(len(form.fields['multiple_offers'].choices), 2)

    def test_cap_excludes_gst_before_and_after_saving_billing(self):
        make_policies()
        self.client.force_login(create_admin())
        file = create_file(self.agent, representation='seller', sale_price_cents=42000000)
        data = {'buyer-commission_mode': '%', 'buyer-entered_value': '2',
                'seller-commission_mode': '%', 'seller-entered_value': '2',
                'seller-office_split_rate': '13.5'}
        preview = office_breakdown_summary(file, billing_preview_sides(file, data))
        self.assertEqual(preview['split_before_gst_cents'], 113400)
        self.assertEqual(preview['office_split_cents'], 119070)
        self.assertEqual(preview['final_pay_cents'], 762930)
        self.assertEqual(preview['cap_after_cents'], 113400)
        for _ in range(2):
            self.assertEqual(self.client.post(file.get_absolute_url() + 'billing/edit/', data).status_code, 302)
        self.agent.refresh_from_db()
        file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 113400)
        posting = FileCapPosting.objects.get(file=file)
        self.assertTrue(posting.excludes_gst)
        self.assertEqual(posting.amount_cents, 113400)
        self.assertEqual(office_breakdown_summary(file)['cap_after_cents'], 113400)

    def test_100_commission_adds_13_50_to_10000_cap_without_gst(self):
        make_policies()
        self.client.force_login(create_admin())
        file = create_file(self.agent, representation='seller', sale_price_cents=500000)
        data = {'buyer-commission_mode': '%', 'buyer-entered_value': '2',
                'seller-commission_mode': '%', 'seller-entered_value': '2',
                'seller-office_split_rate': '13.5'}
        self.assertEqual(self.client.post(file.get_absolute_url() + 'billing/edit/', data).status_code, 302)
        self.agent.refresh_from_db()
        file.refresh_from_db()
        self.assertEqual(self.agent.annual_cap_cents, 1000000)
        self.assertEqual(self.agent.cap_accumulated_cents, 1350)
        self.assertEqual(file.cap_postings.get().amount_cents, 1350)
        figures = office_breakdown_summary(file)
        self.assertEqual(figures['office_split_cents'], 1418)
        self.assertEqual(figures['toward_cap_cents'], 1350)
        self.assertEqual(figures['remaining_after_cents'], 998650)
        page = self.client.get(file.get_absolute_url() + '?tab=billing')
        self.assertContains(page, 'This file · Before GST')
        self.assertContains(page, '$9,986.50')

    def test_historical_posting_preserves_original_crossing_split(self):
        make_policies()
        self.client.force_login(create_admin())
        file = create_file(self.agent, representation='seller', sale_price_cents=42000000)
        old = FileCapPosting.objects.create(file=file, agent=self.agent, cap_before_cents=900000,
                                            amount_cents=100000)
        data = {'seller-commission_mode': '%', 'seller-entered_value': '2'}
        figures = office_breakdown_summary(file, billing_preview_sides(file, data))
        self.assertEqual(figures['office_split_cents'], 125000)
        self.assertEqual(figures['cap_after_cents'], 1000000)
        old.refresh_from_db()
        self.assertFalse(old.excludes_gst)
        self.assertEqual(old.amount_cents, 100000)

    def test_reminders_role_and_optional_home_anniversary(self):
        contact = CrmContact.objects.create(agent=self.agent, name='Repeat investor', classification='customer',
                                            house_anniversary=self.today)
        url = reverse('crm_contact_edit', args=[contact.pk])
        data = dict(name=contact.name, classification='customer', role_tags=['investor', 'customer'],
                    bought_through_agent='False', next_follow_up_date=self.today + timedelta(days=30))
        self.assertEqual(self.client.post(url, data).status_code, 302)
        contact.refresh_from_db()
        self.assertFalse(contact.bought_through_agent)
        self.assertEqual(contact.house_anniversary, self.today)
        self.assertIn('investor', contact.role_tags)
        self.assertContains(self.client.get(reverse('crm_home')), 'Later follow-ups')
        self.assertFalse(any(item['kind'] == 'house_anniversary' for item in month_events(self.agent.user)))

    def test_office_condition_correction_extension_and_removal(self):
        self.client.force_login(create_admin())
        file = create_file(self.agent, status='pending')
        url = file.get_absolute_url() + 'edit/'
        data = file_form_payload(self.agent, address=file.address, status='pending')
        data.pop('conditions_status')
        data.update({'conditions-TOTAL_FORMS': 1, 'conditions-INITIAL_FORMS': 0,
                     'conditions-0-condition_type': 'mortgage',
                     'conditions-0-deadline': self.today, 'conditions-0-extended_to': self.today})
        page = self.client.post(url, data)
        self.assertContains(page, 'Choose a date after the original deadline.')
        self.assertEqual(page.context['form'].errors, {})
        data['conditions-0-extended_to'] = self.today + timedelta(days=3)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.conditions_status, 'yes')
        data.update({'conditions-INITIAL_FORMS': 1, 'conditions-0-id': file.conditions.get().pk,
                     'status': 'active'})
        self.assertEqual(self.client.post(url, data).status_code, 200)
        file.refresh_from_db()
        self.assertEqual(file.status, 'pending')
        data['conditions-0-DELETE'] = 'on'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        file.refresh_from_db()
        self.assertFalse(file.conditions.exists())
        self.assertEqual(file.conditions_status, 'no')
        self.assertEqual(file.billing_pushed_on, self.today)

    def test_own_saved_addresses_only_and_repeat_sale_confirmation(self):
        person = CrmContact.objects.create(agent=self.agent, name='Repeat buyer', address='777 Test Way')
        other = create_agent('outside@example.test')
        CrmContact.objects.create(agent=other, name='Unrelated', address='777 Test Avenue')
        previous = create_file(self.agent, address='777 Test Road', primary_crm_contact=person,
                               primary_crm_contact_role='buyer', postal_code='R3C 1A1')
        addresses = self.client.get(reverse('address_suggestions'), {'q': '777 Test'}).json()['results']
        self.assertCountEqual([r['address'] for r in addresses], [person.address, previous.address])
        data = file_form_payload(self.agent, address=previous.address, representation='seller', list_date='2026-10-01', list_price='525000',
                                 primary_crm_contact=person.pk)
        self.assertContains(self.client.post('/my-files/add/', data), 'form="deal-sheet-form"')
        data['confirm_duplicate_address'] = '1'
        self.assertEqual(self.client.post('/my-files/add/', data).status_code, 302)
        self.assertCountEqual(person.primary_files.values_list('primary_crm_contact_role', flat=True),
                              ['buyer', 'seller'])
